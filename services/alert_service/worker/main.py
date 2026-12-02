# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
Alert Detection Service - Schema-per-Tenant Architecture

A worker with no HTTP API of its own; alerting's HTTP surface is the API gateway (ADR-0031 decision 2).

It runs ALERT_DETECTOR_WORKERS members of one consumer group, each a process owning whole partitions of
the readings topic (ADR-0005 dec 7). The first member, this process, also runs the loops that act on all
tenants at once (ML and drift evaluation, the tenant-status publisher), which one process must own; it
starts the others and stops with any of them.
"""
import asyncio
import asyncpg
import multiprocessing
import os
import signal
import logging
import sys

from config import config, db_ssl_context, member_heartbeat
from repository import RuleRepository, AlertRepository
from rules_engine import RulesEngine
from kafka_consumer import AlertKafkaConsumer
from feature_store import FeatureStore
import tenant_status_publisher
from industryflow_contracts import build_info, quotas

# Configure logging
logging.basicConfig(
    level=getattr(logging, str(config.LOG_LEVEL).upper(), logging.INFO),
    format='%(asctime)s - %(processName)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger(__name__)

# Each loop holds at most one database connection at a time: the first member runs five (the consumer,
# the rule reload, ML and drift evaluation, the tenant-status publisher), every other member two.
FIRST_MEMBER_CONNECTIONS = 5
MEMBER_CONNECTIONS = 2
# How long a stopping member has to leave the group before it is killed: within Compose's and the
# kubelet's grace of 10 s.
MEMBER_STOP_SECONDS = 8.0


async def watch_members(members, parent: int | None = None, interval: float = 1.0) -> None:
    """Return when a member process has exited or, in a member, when the process that started it has
    (its parent id changed): a member is never left consuming alone, nor the group short of one."""
    while True:
        for m in members:
            if not m.is_alive():
                raise RuntimeError(f"{m.name} exited with {m.exitcode}")
        if parent is not None and os.getppid() != parent:
            raise RuntimeError("the first member exited")
        await asyncio.sleep(interval)


async def wait_for_first_exit(tasks, still_running) -> None:
    """Wait until any loop ends. Every loop is meant to run until shutdown, so one that ends while
    the service is still running is a failure: the others are cancelled and RuntimeError is raised,
    so the process exits non-zero and is restarted instead of staying up with a dead loop."""
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    await asyncio.gather(*pending, return_exceptions=True)
    if not still_running():
        return
    task = next(iter(done))
    error = None if task.cancelled() else task.exception()
    raise RuntimeError(f"{tasks[task]} ended unexpectedly: {error!r}") from error


class AlertService:
    """Main Alert Detection Service with schema-per-tenant support"""
    
    def __init__(self, member: int = 0, members=(), parent: int | None = None):
        # This process's member number; the processes of the other members (the first member's), and the
        # first member's process id (another member's).
        self.member = member
        self.members = list(members)
        self.parent = parent
        self.members_task = None
        self.db_pool = None
        self.feature_store = None
        self.rules_engine = None
        self.kafka_consumer = None
        self.running = False
        self.reload_task = None
        self.ml_eval_task = None
        self.drift_eval_task = None
        self.consume_task = None
        self.status_task = None
        self.stop_requested = False
    
    async def initialize(self):
        """Initialize database connection and load rules"""
        logger.info("Initializing Alert Detection Service...")
        
        # Validate configuration
        config.validate()
        
        # Create database connection pool
        logger.info(f"Connecting to database: {config.TIMESCALEDB_HOST}")
        self.db_pool = await asyncpg.create_pool(
            host=config.TIMESCALEDB_HOST,
            port=config.TIMESCALEDB_PORT,
            database=config.TIMESCALEDB_DB,
            user=config.ALERT_SERVICE_DB_USER,
            password=config.ALERT_SERVICE_DB_PASSWORD,
            min_size=1,
            max_size=FIRST_MEMBER_CONNECTIONS if self.member == 0 else MEMBER_CONNECTIONS,
            command_timeout=60,
            ssl=db_ssl_context(),
        )

        # Initialize Feature Store. Fail now if Redis is unreachable: running on with the ML
        # rules reading an empty snapshot would look healthy and never raise an ML alert.
        logger.info("Initializing Feature Store...")
        self.feature_store = FeatureStore(
            redis_url=config.REDIS_URL,
            max_window=100,
            ttl_seconds=3600
        )
        await self.feature_store.ping()
        logger.info("Feature Store initialized")

        # Load rules from all tenant schemas
        await self._load_rules()
        
        # Initialize Kafka consumer
        logger.info("Starting Kafka consumer...")
        self.kafka_consumer = AlertKafkaConsumer(
            config=config,
            rules_engine=self.rules_engine,
            heartbeat_file=member_heartbeat(config.HEARTBEAT_FILE, self.member),
        )
        await self.kafka_consumer.start()
        
        logger.info("Alert Detection Service initialized successfully")
    
    async def _load_rules(self):
        """Load alert rules from all tenant schemas"""
        rule_repo = RuleRepository(self.db_pool)
        alert_repo = AlertRepository(self.db_pool)
        
        # Load rules from all tenants
        tenant_rules, unread = await rule_repo.load_all_tenant_rules()
        
        total_rules = sum(len(rules) for rules in tenant_rules.values())
        logger.info(f"Loaded {total_rules} rules from {len(tenant_rules)} tenants")
        
        # Initialize or update rules engine
        if self.rules_engine:
            self.rules_engine.update_rules(tenant_rules, unread)
        else:
            self.rules_engine = RulesEngine(
                tenant_rules=tenant_rules,
                unloaded=unread,
                alert_repo=alert_repo,
                feature_store=self.feature_store,
                ml_service_url=config.ML_SERVICE_URL,
                internal_service_token=config.INTERNAL_SERVICE_TOKEN,
                cooldown_seconds=config.ALERT_COOLDOWN_SECONDS,
                dedup_cache_max=config.ALERT_DEDUP_CACHE_MAX,
                feature_max_age_seconds=config.FEATURE_MAX_AGE_SECONDS,
            )
    
    async def _periodic_reload(self):
        """Periodically reload rules from database"""
        while self.running:
            try:
                await asyncio.sleep(config.RULE_RELOAD_INTERVAL)
                logger.info("Reloading alert rules from database...")
                await self._load_rules()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error during rule reload: {e}", exc_info=True)

    async def _periodic_ml_evaluation(self):
        """Periodically evaluate ML rules at equipment level"""
        logger.info("ML evaluation task started - waiting 15 seconds for Feature Store to populate")
        # Wait a bit on startup to let Feature Store populate
        await asyncio.sleep(15)
        logger.info("ML evaluation task - starting periodic evaluation loop")

        while self.running:
            try:
                # Get all equipment IDs with ML rules
                equipment_to_evaluate = set()
                for company_id, rules in self.rules_engine.tenant_rules.items():
                    for rule in rules:
                        if rule.get('enabled') and rule.get('detection_type') == 'ml':
                            equipment_id = rule.get('equipment_id')
                            if equipment_id:
                                # Convert UUID to string for comparison
                                equipment_to_evaluate.add((str(equipment_id), company_id))

                # Evaluate ML rules for each equipment
                if equipment_to_evaluate:
                    logger.info(f"Evaluating ML rules for {len(equipment_to_evaluate)} equipment(s)")
                    for equipment_id, company_id in equipment_to_evaluate:
                        try:
                            alerts = await self.rules_engine.evaluate_equipment_ml_rules(
                                equipment_id=equipment_id,
                                company_id=company_id
                            )
                            if alerts:
                                logger.info(f"Generated {len(alerts)} ML alert(s) for equipment {equipment_id[:8]}...")
                        except Exception as e:
                            logger.error(f"Failed to evaluate ML for equipment {equipment_id}: {e}")

                # Run every 10 seconds
                await asyncio.sleep(10)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error during ML evaluation: {e}", exc_info=True)
                await asyncio.sleep(10)
    
    async def _periodic_drift_evaluation(self):
        """Periodically evaluate model-drift ('statistical') rules (ADR-0021 dec 5).

        Windowed and periodic, independent of the per-reading anomaly path: each cycle asks
        ml-service to score drift for every tenant's drift rules over a trailing window, and
        fires a statistical alert when a rule's threshold is crossed. Cadence is coarse
        (hourly by default) because drift moves on a slow timescale.
        """
        # Small startup delay so rules are loaded before the first pass.
        await asyncio.sleep(30)
        logger.info(f"Drift evaluation task started (interval {config.DRIFT_EVAL_INTERVAL}s, "
                    f"window {config.DRIFT_WINDOW_MINUTES}m)")

        while self.running:
            try:
                companies = list(self.rules_engine.tenant_rules.keys())
                for company_id in companies:
                    try:
                        alerts = await self.rules_engine.evaluate_drift_rules(
                            company_id=company_id,
                            window_minutes=config.DRIFT_WINDOW_MINUTES,
                            default_share_threshold=config.DRIFT_SHARE_THRESHOLD,
                        )
                        if alerts:
                            logger.info(f"Generated {len(alerts)} drift alert(s) for tenant {company_id}")

                        # ADR-0022 dec 4: right after the drift pass (so "sustained drift" sees
                        # this cycle's alerts), recommend retraining for any model that also shows
                        # label-derived precision decay. A recommendation, not automated training.
                        if config.RETRAIN_RECO_ENABLED:
                            recos = await self.rules_engine.evaluate_retrain_recommendations(
                                company_id=company_id,
                                precision_floor=config.RETRAIN_PRECISION_FLOOR,
                                min_labels=config.RETRAIN_MIN_LABELS,
                                min_drift_alerts=config.RETRAIN_MIN_DRIFT_ALERTS,
                                precision_window_days=config.RETRAIN_PRECISION_WINDOW_DAYS,
                                drift_lookback_hours=config.RETRAIN_DRIFT_LOOKBACK_HOURS,
                                cooldown_seconds=config.RETRAIN_RECO_COOLDOWN_SECONDS,
                            )
                            if recos:
                                logger.info(f"Generated {len(recos)} retrain recommendation(s) for tenant {company_id}")
                    except Exception as e:
                        logger.error(f"Failed drift evaluation for tenant {company_id}: {e}")

                await asyncio.sleep(config.DRIFT_EVAL_INTERVAL)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Error during drift evaluation: {e}", exc_info=True)
                await asyncio.sleep(config.DRIFT_EVAL_INTERVAL)

    async def run(self):
        """Main service loop"""
        if self.stop_requested:  # a signal arrived during initialize()
            return
        self.running = True

        # Every member reloads the rules and consumes its partitions.
        self.reload_task = asyncio.create_task(self._periodic_reload())
        self.consume_task = asyncio.create_task(
            self.kafka_consumer.consume_messages()
        )
        tasks = {self.reload_task: "reload_task", self.consume_task: "consume_task"}
        if self.members or self.parent is not None:
            self.members_task = asyncio.create_task(watch_members(self.members, self.parent))
            tasks[self.members_task] = "members_task"
        if self.member != 0:
            logger.info(f"Alert detection member {self.member} is running")
            await wait_for_first_exit(tasks, lambda: self.running)
            return

        # The first member alone runs what acts on every tenant at once.
        self.ml_eval_task = asyncio.create_task(self._periodic_ml_evaluation())
        # Periodic drift evaluation (ADR-0021)
        self.drift_eval_task = asyncio.create_task(self._periodic_drift_evaluation())

        # Publish every tenant's status for ingestion (ADR-0033 dec 3), on its own timer.
        self.status_task = asyncio.create_task(tenant_status_publisher.run(
            self.db_pool, self.kafka_consumer.send,
            config.KAFKA_TOPIC_TENANT_STATUS, config.TENANT_STATUS_PUBLISH_SECONDS,
            self.feature_store.redis_client,  # the capability store: the hub reads the copies there
            # The stored-data caps a tenant's measurements are held to (ADR-0049 dec 11, 12).
            tenant_status_publisher.StoredCaps(
                defaults={quotas.STORED_DATABASE_GIB: config.TENANT_QUOTA_STORED_DATABASE_GIB,
                          quotas.STORED_OBJECT_GIB: config.TENANT_QUOTA_STORED_OBJECT_GIB},
                stale_seconds=config.TENANT_USAGE_STALE_SECONDS),
            # The caps each tenant takes its share of a derived capacity of (ADR-0049 dec 14).
            tenant_status_publisher.DerivedCaps(
                settings=config.TENANT_QUOTA_DERIVED_SETTINGS,
                capacities=config.TENANT_QUOTA_CAPACITIES),
        ))

        logger.info("Alert Detection Service is running")
        logger.info(f"Rule reload interval: {config.RULE_RELOAD_INTERVAL}s")
        logger.info("ML evaluation interval: 10s")
        logger.info(f"Drift evaluation interval: {config.DRIFT_EVAL_INTERVAL}s")
        logger.info(f"Tenant status: {config.KAFKA_TOPIC_TENANT_STATUS} every "
                    f"{config.TENANT_STATUS_PUBLISH_SECONDS}s")

        logger.info(f"Group members: {len(self.members) + 1}")
        tasks.update({self.ml_eval_task: "ml_eval_task", self.drift_eval_task: "drift_eval_task",
                      self.status_task: "status_task"})
        await wait_for_first_exit(tasks, lambda: self.running)

    def stop(self):
        """Signal handler: stop the loops; main() then shuts down cleanly."""
        logger.info("Stop requested")
        self.stop_requested = True
        self.running = False
        if self.kafka_consumer:
            self.kafka_consumer.running = False
        for task in (self.reload_task, self.ml_eval_task, self.drift_eval_task, self.consume_task,
                     self.status_task, self.members_task):
            if task:
                task.cancel()
    
    async def shutdown(self):
        """Gracefully shutdown the service"""
        logger.info("Shutting down Alert Detection Service...")
        self.running = False

        # Cancel tasks
        if self.reload_task:
            self.reload_task.cancel()
        if self.ml_eval_task:
            self.ml_eval_task.cancel()
        if self.drift_eval_task:
            self.drift_eval_task.cancel()
        if self.consume_task:
            self.consume_task.cancel()
        if self.status_task:
            self.status_task.cancel()
        if self.members_task:
            self.members_task.cancel()

        # Stop Kafka consumer
        if self.kafka_consumer:
            await self.kafka_consumer.stop()

        # Close Feature Store
        if self.feature_store:
            await self.feature_store.close()
            logger.info("Feature Store closed")

        # Close database pool
        if self.db_pool:
            await self.db_pool.close()

        logger.info("Alert Detection Service stopped")


async def main(member: int = 0, members=(), parent: int | None = None):
    """One member's entry point. Exits non-zero when initialisation fails or any loop dies."""
    service = AlertService(member, members, parent)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, service.stop)

    exit_code = 0
    try:
        await service.initialize()
        await service.run()
    except Exception as e:
        logger.error(f"Fatal error: {e}", exc_info=True)
        exit_code = 1
    finally:
        await service.shutdown()
    return exit_code


def run_member(member: int, parent: int) -> None:
    """Another member's process: its own consumer and rule reload, stopped with the first member."""
    sys.exit(asyncio.run(main(member, parent=parent)))


def start_members(count: int) -> list:
    """The processes of members 1 .. count - 1, each started fresh (spawn): a fork would copy this
    process's event loop and sockets."""
    ctx = multiprocessing.get_context("spawn")
    members = [ctx.Process(target=run_member, args=(i, os.getpid()), name=f"member-{i}") for i in range(1, count)]
    for m in members:
        m.start()
    return members


def stop_members(members, timeout: float = MEMBER_STOP_SECONDS) -> None:
    """Ask every member to leave the group, then kill what has not within ``timeout``."""
    for m in members:
        if m.is_alive():
            m.terminate()
    for m in members:
        m.join(timeout)
        if m.is_alive():
            m.kill()
            m.join()


def serve(count: int) -> int:
    """Run the group's ``count`` members: this process the first, the others in processes of their own.
    The exit is non-zero when any member failed."""
    if count < 1:
        logger.error(f"ALERT_DETECTOR_WORKERS must be at least 1, not {count}")
        return 1
    members = start_members(count)
    try:
        code = asyncio.run(main(0, members))
    finally:
        stop_members(members)
    return code


if __name__ == "__main__":
    # The commit this image was built from, alone on a port of its own (ADR-0016 dec 8): the worker serves
    # no other metrics and no HTTP API (ADR-0031 dec 2). It fails soft and is not part of liveness.
    build_info.serve("alert-service-detector")
    sys.exit(serve(config.ALERT_DETECTOR_WORKERS))
