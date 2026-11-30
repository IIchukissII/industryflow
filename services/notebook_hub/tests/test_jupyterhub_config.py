# SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
#
# SPDX-License-Identifier: AGPL-3.0-or-later

"""
`jupyterhub_config.py` actually loads — under both spawner profiles (ADR-0018).

Nothing in CI stood the hub up, and nothing loaded its config: the other hub tests cover capability
minting and identity, and the image build only proves the packages install. So the file that wires
the whole hub — a custom `Authenticator` subclass, a `BaseHandler`, the spawner class, the
per-session capability hook — was executed for the first time only when a real hub started. A
JupyterHub major could rewrite any of those base classes and every check would stay green.

This loads the real config the way JupyterHub does (a `traitlets` Config plus the `get_config()` the
hub injects) and asserts what the ADRs decided is still wired:

  * ADR-0018 — the spawner is a *deployment profile*, chosen by `NOTEBOOK_SPAWNER`. BOTH profiles
    must load: KubeSpawner (pods) and DockerSpawner (containers).
  * ADR-0012 — the per-session capability handles are minted in the spawner's `pre_spawn_hook`. If a
    major silently dropped the hook, the kernel would spawn with no credentials and the failure would
    surface as a broken notebook, not as a red test.
  * ADR-0014 — the hub has no login of its own; it authenticates from the platform session through
    the header-driven `ProxyHeaderAuthenticator`.

What this does NOT prove is a real spawn. Actually starting a pod needs a cluster, and there isn't
one — that stays cluster-gated. This is the line between "the config still means what it said" and
"the spawn works", and only the first is honestly testable here.
"""
import inspect
import os
import sys
from pathlib import Path

import pytest
from traitlets.config import Config

HUB_DIR = Path(__file__).resolve().parents[1]
CONFIG = HUB_DIR / "jupyterhub_config.py"

# The config reads these at import; they are deployment values, not secrets.
BASE_ENV = {
    # The two browser origins (ADR-0048); the hub does not start unless they differ.
    "NOTEBOOK_PLATFORM_ORIGIN": "https://app.example.com",
    "NOTEBOOK_ORIGIN": "https://app.example.com:8444",
    "REDIS_HOST": "localhost",
    "REDIS_PORT": "6379",
    "NOTEBOOK_IMAGE_AUTHORING": "industryflow/notebook-authoring:test",
    "NOTEBOOK_IMAGE_ANALYTICS": "industryflow/notebook-analytics:test",
    "NOTEBOOK_NETWORK": "industryflow-network",  # DockerSpawner profile requires it
    # A test value of the SSO proxy's secret (ADR-0014 dec 3); the hub refuses to start without one.
    "NOTEBOOK_SSO_PROXY_SECRET": "0123456789abcdef0123456789abcdef",
    # A Docker host's notebook pool and its swap (ADR-0018 dec 6), large enough that no other test meets them.
    "NOTEBOOK_MEMORY_SHARE_MIB": str(1024 * 1024),
    "NOTEBOOK_SWAP_SHARE_MIB": str(1024 * 1024),
    # What the pool guarantees a session of each profile: its measured resident need (ADR-0050 dec 5).
    "NOTEBOOK_AUTHORING_GUARANTEE_MIB": "627",
    "NOTEBOOK_ANALYTICS_GUARANTEE_MIB": "72",
    "NOTEBOOK_CGROUP_PARENT": "industryflow-notebooks.slice",
    # The notebook quota and the sessions' PriorityClass on Kubernetes (ADR-0050 dec 7).
    "NOTEBOOK_QUOTA_NAME": "industryflow-notebooks",
    "NOTEBOOK_PRIORITY_CLASS": "industryflow-notebooks",
}
# The pool a Kubernetes test's notebook quota holds, in bytes.
KUBE_POOL = 8192 * 1024 * 1024
BUDGET = [k for k in BASE_ENV if k.startswith("NOTEBOOK_") and k.endswith("_MIB")]
PROXY_SECRET = BASE_ENV["NOTEBOOK_SSO_PROXY_SECRET"]


def _load(profile: str, **overrides) -> Config:
    """Execute jupyterhub_config.py exactly as JupyterHub does, and hand back the Config it built."""
    return _load_ns(profile, **overrides)[0]


def _load_ns(profile: str, **overrides):
    """As ``_load``, plus the module namespace the config ran in (its hooks' globals).

    ``overrides`` replace BASE_ENV entries for this load; a value of None removes the variable.
    """
    for key, value in {**BASE_ENV, "NOTEBOOK_SPAWNER": profile, **overrides}.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    sys.path.insert(0, str(HUB_DIR))
    try:
        cfg = Config()
        namespace = {"c": cfg, "get_config": lambda: cfg, "__file__": str(CONFIG), "__name__": "__main__"}
        exec(compile(CONFIG.read_text(), str(CONFIG), "exec"), namespace)  # noqa: S102
        # The shared store of tenant quotas, empty: the defaults hold (ADR-0049).
        from industryflow_contracts import testing

        namespace["_QUOTA_STORE"] = namespace["_OVERRIDE_STORE"] = testing.sync_redis(rebuilt=False)
        if profile == "kube":
            # The notebook quota a cluster would hold: no cluster here (kube_pool reads one).
            async def kube_pool(spawner, _pool=KUBE_POOL):
                return _pool

            namespace["kube_pool"] = kube_pool
        return cfg, namespace
    finally:
        sys.path.remove(str(HUB_DIR))


@pytest.mark.parametrize(
    "profile, spawner_class",
    [("kube", "kubespawner.KubeSpawner"), ("docker", "dockerspawner.DockerSpawner")],
)
def test_both_spawner_profiles_load(profile, spawner_class):
    """ADR-0018 dec 1: the spawner is selected by configuration, so neither profile may rot."""
    import importlib

    cfg = _load(profile)
    module, name = spawner_class.rsplit(".", 1)
    base = getattr(importlib.import_module(module), name)
    # The deployment's spawner, carrying the capability lifecycle (ADR-0015 dec 2).
    assert issubclass(cfg.JupyterHub.spawner_class, base)
    assert cfg.JupyterHub.spawner_class.__name__.startswith("CapabilityLifecycle")


@pytest.mark.parametrize("profile, section", [("kube", "KubeSpawner"), ("docker", "DockerSpawner")])
def test_capability_minting_hook_is_wired(profile, section):
    """ADR-0012: the kernel's per-session credentials are minted here, or it spawns with none."""
    hook = getattr(_load(profile), section).pre_spawn_hook
    assert hook.__name__ == "bind_identity_and_profile"
    assert inspect.iscoroutinefunction(hook), "the hook awaits the capability store; it must stay async"


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_hub_authenticates_from_the_platform_session(profile):
    """ADR-0014 dec 1: the hub has no login and no user store of its own."""
    authenticator = _load(profile).JupyterHub.authenticator_class
    assert authenticator.__name__ == "ProxyHeaderAuthenticator"


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_idle_culler_service_survives(profile):
    """Ephemeral compute (ADR-0020) leans on the culler; idle-culler 2.x must still register."""
    assert "idle-culler" in [s["name"] for s in _load(profile).JupyterHub.services]


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_hub_migrates_its_own_state_db(profile):
    """
    A hub that meets an older schema than its version expects does not warn — it exits, and the
    container crash-loops. JupyterHub 5 has exactly such a schema, so an in-place upgrade from 4.x
    dies on start unless the hub migrates itself. This trait is the difference between an image an
    operator can roll forward and one that needs an undocumented manual step.
    """
    assert _load(profile).JupyterHub.upgrade_db is True


# --------------------------------------------------------------------------------------------------
# Capability lifecycle (ADR-0015 dec 2, ADR-0012 dec 6): minted per server, refreshed while it is
# healthy, revoked when it stops or is respawned, and the server stopped once they are revoked from
# elsewhere. Driven through the real config's hooks and spawner class, on the Redis adapter over
# industryflow_contracts.testing's store (test_capabilities._store).
# --------------------------------------------------------------------------------------------------

import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
import uuid  # noqa: E402

sys.path.insert(0, str(HUB_DIR / "tests"))
from industryflow_contracts import capability_audit as audit  # noqa: E402
from test_capabilities import _data, _events, _multis, _redis, _store, _stream, _ttl  # noqa: E402


class _User:
    def __init__(self, name, company_id, role="engineer"):
        self.name = name
        self._state = {"company_id": company_id, "role": role}
        self.spawners = {}
        # The hub's record of users, which the quota check reads (quota.running_for).
        self.settings = {"users": {name: self}}

    async def get_auth_state(self):
        return self._state


class _Spawner:
    """What the spawn hook and the lifecycle hooks touch on a real spawner."""

    def __init__(self, user, name=""):
        self.user, self.name = user, name
        self.environment = {}
        self.extra_create_kwargs = {}
        self.extra_labels = {}
        self.log = logging.getLogger("test-spawner")
        self._log_name = f"{user.name}:{name}"
        self.active, self.pending, self.ready = True, None, True
        # A real spawner's memory limit until the spawn hook sets it, and its host settings.
        self.mem_limit = None
        self.extra_host_config = {}


def _hub(profile="docker"):
    cfg, ns = _load_ns(profile)
    store = _store()
    ns["_STORE"] = store
    return cfg, ns, store


def _handles(store):
    return {k[len("nbcap:"):] for k in _data(store) if k.startswith("nbcap:")}


def _spawn(ns, spawner):
    asyncio.run(ns["bind_identity_and_profile"](spawner))


@pytest.mark.parametrize("profile, section", [("kube", "KubeSpawner"), ("docker", "DockerSpawner")])
def test_stopping_a_server_revokes_its_handles(profile, section):
    cfg, ns, store = _hub(profile)
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    minted = _handles(store)
    assert spawner.environment["INDUSTRYFLOW_API_CAPABILITY"] in minted
    assert spawner.environment["INDUSTRYFLOW_SQL_CAPABILITY"] in minted

    assert cfg.Spawner.post_stop_hook.__name__ == "revoke_server_capabilities"
    asyncio.run(cfg.Spawner.post_stop_hook(spawner))
    assert _handles(store) == set()


def test_a_respawn_revokes_what_the_previous_run_still_held():
    _, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    first = _handles(store)
    _spawn(ns, spawner)  # no stop in between: the hub never saw it (e.g. it crashed)
    assert first and not (first & _handles(store))
    assert _handles(store) == set(spawner.environment[k] for k in (
        "INDUSTRYFLOW_API_CAPABILITY", "INDUSTRYFLOW_SQL_CAPABILITY"))


class _BaseSpawner:
    """Stands in for DockerSpawner/KubeSpawner under the lifecycle subclass; ``running`` is the
    backend (the container or pod)."""

    def __init__(self, spawner):
        self.__dict__.update(spawner.__dict__)
        self.running = True
        self.notified = False

    async def start(self):
        self.running = True

    async def stop(self):
        self.running = False

    async def poll(self):
        return None if self.running else 0

    async def poll_and_notify(self):
        status = await self.poll()
        if status is None:
            return None
        # The hub's path for a server that stopped: route removed, then JupyterHub's User.stop,
        # which stops the backend only while poll() says it runs, and forgets the server.
        self.notified = True
        if await self.poll() is None:
            await self.stop()
        return status


def test_a_healthy_server_keeps_its_handles_alive():
    _, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    for key in _redis(store).keys("*"):
        if not key.startswith(b"nbcap-audit"):
            _redis(store).expire(key, 5)  # nearly expired
    live = ns["with_capability_lifecycle"](_BaseSpawner)(spawner)

    assert asyncio.run(live.poll_and_notify()) is None
    ttl = ns["CAPABILITY_TTL_SECONDS"]
    assert all(ttl - 1 <= _ttl(store, f"nbcap:{h}") <= ttl for h in _handles(store))
    assert live.notified is False


def test_a_server_whose_handles_were_revoked_elsewhere_is_stopped():
    import capabilities as cap

    _, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    live = ns["with_capability_lifecycle"](_BaseSpawner)(spawner)

    cap.revoke_user(store, "u-1")  # the platform's logout
    assert asyncio.run(live.poll_and_notify()) is None   # noticed...
    assert asyncio.run(live.poll_and_notify()) == 0      # ...and reported stopped at the next poll
    assert live.notified is True
    assert live.running is False                         # the container itself is gone, not orphaned

    asyncio.run(live.start())  # a respawn is a fresh server
    assert asyncio.run(live.poll()) is None


def test_a_store_outage_does_not_stop_servers():
    _, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    live = ns["with_capability_lifecycle"](_BaseSpawner)(spawner)

    def down(*a, **k):
        raise ConnectionError("store unreachable")

    store.expire = down
    assert asyncio.run(live.poll_and_notify()) is None
    assert asyncio.run(live.poll_and_notify()) is None
    assert live.notified is False


# --------------------------------------------------------------------------------------------------
# The capability-use record (ADR-0042): the hub records each mint with it, each revocation, and the
# start and stop of the environment — through the real config's hooks, never with a handle in it.
# --------------------------------------------------------------------------------------------------

def _kinds(store):
    return [e["kind"] for e in _events(store)]


def test_a_spawn_records_each_mint_and_the_environment_started():
    _, ns, store = _hub()
    cid = str(uuid.uuid4())
    spawner = _Spawner(_User("u-1", cid))
    _spawn(ns, spawner)
    minted = _events(store, "minted")
    assert {e["audience"] for e in minted} == {"api", "sql"}
    # Each mint is one MULTI carrying its entry, its index under the user, and its record.
    multis = _multis(store)
    assert len(multis) == len(minted)
    for multi in multis:
        assert [c for c, _key in multi] == ["HSET", "EXPIRE", "SET", "XADD"]
        assert multi[0][1] == "nbcap-user:u-1" and multi[2][1].startswith("nbcap:")
        assert multi[3][1] == audit.STREAM_KEY
    assert {m[2][1] for m in multis} == {f"nbcap:{h}" for h in _handles(store)}
    (started,) = _events(store, "environment_started")
    assert (started["user"], started["company_id"], started["plane"]) == ("u-1", cid, "hub")
    assert started["detail"] == "server= profile=authoring"
    assert _kinds(store)[-1] == "environment_started"
    handles = [v for k, v in spawner.environment.items() if k.endswith("_CAPABILITY")]
    assert handles and all(h not in json.dumps(_stream(store)) for h in handles)


def test_stopping_a_server_records_its_revocations_and_the_environment_stopped():
    cfg, ns, store = _hub()
    cid = str(uuid.uuid4())
    spawner = _Spawner(_User("u-1", cid))
    _spawn(ns, spawner)
    ids = {e["handle_id"] for e in _events(store, "minted")}
    asyncio.run(cfg.Spawner.post_stop_hook(spawner))
    revoked = _events(store, "revoked")
    assert {e["handle_id"] for e in revoked} == ids
    assert {e["reason"] for e in revoked} == {"server_stopped"}
    (stopped,) = _events(store, "environment_stopped")
    assert (stopped["user"], stopped["company_id"], stopped["reason"]) == ("u-1", cid, "server_stopped")
    assert _kinds(store)[-1] == "environment_stopped"

    asyncio.run(cfg.Spawner.post_stop_hook(spawner))  # a second stop revokes nothing more
    assert len(_events(store, "revoked")) == len(ids)


def test_a_respawn_records_what_it_revoked_as_respawn():
    _, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    first = {e["handle_id"] for e in _events(store, "minted")}
    _spawn(ns, spawner)  # no stop in between
    revoked = _events(store, "revoked")
    assert {e["handle_id"] for e in revoked} == first
    assert {e["reason"] for e in revoked} == {"respawn"}


def test_a_server_stopped_because_its_handles_were_revoked_elsewhere_records_why():
    import capabilities as cap

    cfg, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    live = ns["with_capability_lifecycle"](_BaseSpawner)(spawner)
    cap.revoke_user(store, "u-1")  # the platform's logout
    asyncio.run(live.poll_and_notify())
    asyncio.run(cfg.Spawner.post_stop_hook(live))  # the hub's User.stop, once poll reports it stopped
    (stopped,) = _events(store, "environment_stopped")
    assert stopped["reason"] == "capabilities_revoked"
    # Recorded revoked once, by whoever removed them, not again by the stop.
    assert {e["reason"] for e in _events(store, "revoked")} == {"user_signed_out"}

    asyncio.run(live.start())
    asyncio.run(cfg.Spawner.post_stop_hook(live))  # a later ordinary stop is not mislabelled
    assert _events(store, "environment_stopped")[-1]["reason"] == "server_stopped"


# --------------------------------------------------------------------------------------------------
# Hub session re-checked against the platform identity (ADR-0014)
# --------------------------------------------------------------------------------------------------

class _Request:
    def __init__(self, headers):
        self.headers = headers


class _Handler:
    def __init__(self, headers):
        self.request = _Request(headers)
        self.stopped = []

    async def stop_single_user(self, user, name):
        self.stopped.append((user.name, name))


def _identity_headers(user, company_id, role="engineer", secret=PROXY_SECRET):
    """The headers the SSO proxy forwards: the verified identity plus the proxy's secret."""
    headers = {"X-IF-User": user, "X-IF-Company-Id": company_id, "X-IF-Role": role}
    if secret is not None:
        headers["X-IF-SSO-Proxy-Secret"] = secret
    return headers


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_hub_login_is_rechecked_often_and_before_spawn(profile):
    cfg = _load(profile)
    assert 0 < cfg.Authenticator.auth_refresh_age <= 300
    assert cfg.Authenticator.refresh_pre_spawn is True
    assert cfg.JupyterHub.shutdown_on_logout is True


def _refresh(user, headers):
    cfg = _load("docker")
    authenticator = cfg.JupyterHub.authenticator_class()
    handler = _Handler(headers)
    return asyncio.run(authenticator.refresh_user(user, handler)), handler


def test_the_same_identity_keeps_the_login():
    cid = str(uuid.uuid4())
    ok, handler = _refresh(_User("u-1", cid), _identity_headers("u-1", cid))
    assert ok is True and handler.stopped == []


def test_another_platform_user_behind_the_cookie_ends_the_login():
    cid = str(uuid.uuid4())
    user = _User("u-1", cid)
    user.spawners[""] = _Spawner(user)
    ok, handler = _refresh(user, _identity_headers("u-2", cid))
    # u-1's server is u-1's, and stays; the cookie no longer speaks for whoever is at the browser.
    assert ok is False and handler.stopped == []


@pytest.mark.parametrize("over", [{"company_id": None}, {"role": "operator"}])
def test_same_user_with_another_tenant_or_role_ends_login_and_stops_servers(over):
    cid = str(uuid.uuid4())
    user = _User("u-1", cid)
    user.spawners[""] = _Spawner(user)
    headers = _identity_headers("u-1", cid)
    if "company_id" in over:
        headers["X-IF-Company-Id"] = str(uuid.uuid4())
    if "role" in over:
        headers["X-IF-Role"] = over["role"]
    ok, handler = _refresh(user, headers)
    assert ok is False and handler.stopped == [("u-1", "")]
    # Its stop is recorded as caused by the changed identity (ADR-0042 dec 1).
    assert user.spawners[""]._stop_reason == "identity_changed"


def test_a_stop_for_a_changed_identity_records_that_reason():
    cfg, ns, store = _hub()
    spawner = _Spawner(_User("u-1", str(uuid.uuid4())))
    _spawn(ns, spawner)
    spawner._stop_reason = "identity_changed"  # what refresh_user leaves before stopping it
    asyncio.run(cfg.Spawner.post_stop_hook(spawner))
    assert {e["reason"] for e in _events(store, "revoked")} == {"identity_changed"}
    assert _events(store, "environment_stopped")[0]["reason"] == "identity_changed"
    assert spawner._stop_reason is None


def test_a_stop_is_recorded_under_the_tenant_the_server_was_started_for():
    # A changed identity's new login can replace the auth state before a slow stop's hook runs.
    cfg, ns, store = _hub()
    old, new = str(uuid.uuid4()), str(uuid.uuid4())
    spawner = _Spawner(_User("u-1", old))
    _spawn(ns, spawner)
    spawner.user._state["company_id"] = new
    asyncio.run(cfg.Spawner.post_stop_hook(spawner))
    assert _events(store, "environment_stopped")[0]["company_id"] == old


def test_token_authenticated_api_calls_are_not_judged_by_headers_they_never_carry():
    ok, handler = _refresh(_User("u-1", str(uuid.uuid4())), {"Authorization": "token abc"})
    assert ok is True and handler.stopped == []


@pytest.mark.parametrize("secret", [None, "", "wrong-" + PROXY_SECRET, PROXY_SECRET[:-1]])
def test_identity_headers_without_the_proxy_secret_are_not_evidence(secret):
    """A kernel calls the hub API with its token and may add any header. Without the proxy's secret
    those headers neither end the login nor mark it stale (which would stop the user's servers)."""
    user = _User("u-1", str(uuid.uuid4()))
    user.spawners[""] = _Spawner(user)
    headers = {"Authorization": "token abc",
               **_identity_headers("u-1", str(uuid.uuid4()), "operator", secret)}
    ok, handler = _refresh(user, headers)
    assert ok is True and handler.stopped == []


# --------------------------------------------------------------------------------------------------
# The login route honours a forwarded identity only from the SSO proxy (ADR-0014 dec 3). Kernels
# reach the hub API, which is the same application as the login route, so the identity headers
# alone prove nothing; the proxy's secret is what a kernel cannot present.
# --------------------------------------------------------------------------------------------------

class _LoginHandler:
    """What the login handler touches on a real JupyterHub handler."""

    def __init__(self, headers):
        self.request = _Request(headers)
        self.cookie_for = None
        self.redirected = None
        self.logged_in = []

    async def auth_to_user(self, auth):
        self.logged_in.append(auth)
        return _User(auth["name"], auth["auth_state"]["company_id"], auth["auth_state"]["role"])

    def set_login_cookie(self, user):
        self.cookie_for = user

    def get_next_url(self, user):
        return "/jupyter/hub/home"

    def redirect(self, url):
        self.redirected = url


def _login(headers, profile="docker"):
    from tornado import web

    cfg = _load(profile)
    (route, handler_class), = cfg.JupyterHub.authenticator_class().get_handlers(None)
    assert route == r"/login"
    fake = _LoginHandler(headers)
    try:
        asyncio.run(handler_class.get(fake))
    except web.HTTPError as e:
        return e.status_code, fake
    return 200, fake


@pytest.mark.parametrize("profile", ["kube", "docker"])
@pytest.mark.parametrize("secret", [None, "", "x", "wrong-" + PROXY_SECRET, PROXY_SECRET[:-1],
                                    PROXY_SECRET.upper(), PROXY_SECRET + "0"])
def test_a_forged_login_without_the_proxy_secret_is_refused(profile, secret):
    """The cross-tenant escape: a kernel on the hub's network sends another tenant's identity to the
    login route. It must get no session, as anyone."""
    status, fake = _login(_identity_headers("victim", str(uuid.uuid4()), "admin", secret), profile)
    assert status == 401
    assert fake.logged_in == [] and fake.cookie_for is None and fake.redirected is None


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_the_sso_proxy_login_establishes_the_forwarded_identity(profile):
    cid = str(uuid.uuid4())
    status, fake = _login(_identity_headers("u-1", cid, "engineer"), profile)
    assert status == 200
    assert fake.logged_in == [{"name": "u-1", "auth_state": {"company_id": cid, "role": "engineer"}}]
    assert fake.cookie_for.name == "u-1" and fake.redirected == "/jupyter/hub/home"


def test_the_proxy_secret_does_not_stand_in_for_the_identity():
    status, fake = _login({"X-IF-SSO-Proxy-Secret": PROXY_SECRET})
    assert status == 401 and fake.cookie_for is None


@pytest.mark.parametrize("value", [None, "", "CHANGE_ME_openssl_rand_hex_32", "changeme" + "a" * 32,
                                   "short", "a" * 31, "has space " + "a" * 32, '"$x' + "a" * 32])
def test_the_hub_does_not_start_without_a_usable_proxy_secret(value):
    """Fail closed: a hub that cannot tell the proxy from a kernel must not run at all."""
    try:
        with pytest.raises(ValueError, match="NOTEBOOK_SSO_PROXY_SECRET"):
            _load("docker", NOTEBOOK_SSO_PROXY_SECRET=value)
    finally:
        os.environ["NOTEBOOK_SSO_PROXY_SECRET"] = PROXY_SECRET


@pytest.mark.parametrize("value", ["/jupyter", "jupyter/", "/a.b/", "/a//", "/ju pyter/", ""])
def test_the_hub_does_not_start_with_a_base_url_the_proxy_cannot_match(value):
    # The SSO proxy matches routes by the base URL literally; one it cannot match checks no server.
    try:
        with pytest.raises(ValueError, match="NOTEBOOK_BASE_URL"):
            _load("docker", NOTEBOOK_BASE_URL=value)
    finally:
        os.environ.pop("NOTEBOOK_BASE_URL", None)


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_the_proxy_secret_never_reaches_a_kernel(profile):
    _, ns, _ = _hub(profile)
    spawner = _Spawner(_User("u-1", str(uuid.uuid4()), role="admin"))
    _spawn(ns, spawner)
    assert "NOTEBOOK_SSO_PROXY_SECRET" not in spawner.environment
    assert PROXY_SECRET not in "".join(map(str, spawner.environment.values()))


@pytest.mark.parametrize("value", ["", "admin,data_scientist", "operator"])
def test_the_hub_does_not_start_with_an_unknown_authoring_role(value):
    """ADR-0014 dec 4: the role-to-profile mapping is configuration, checked against the platform's
    roles; a misspelt role fails the load instead of silently giving its users the other profile."""
    try:
        with pytest.raises(ValueError, match="NOTEBOOK_AUTHORING_ROLES"):
            _load("docker", NOTEBOOK_AUTHORING_ROLES=value)
    finally:
        os.environ.pop("NOTEBOOK_AUTHORING_ROLES", None)


@pytest.mark.parametrize(
    "configured, role, profile",
    [
        (None, "engineer", "authoring"),
        (None, "observer", "analytics"),
        ("admin", "engineer", "analytics"),
        ("admin,observer", "observer", "authoring"),
    ],
)
def test_the_configured_mapping_selects_the_spawn_profile(configured, role, profile):
    try:
        _, ns = _load_ns("docker", NOTEBOOK_AUTHORING_ROLES=configured)
        ns["_STORE"] = _store()
        spawner = _Spawner(_User("u-1", str(uuid.uuid4()), role=role))
        _spawn(ns, spawner)
        assert spawner.environment["INDUSTRYFLOW_PROFILE"] == profile
        assert spawner.extra_create_kwargs["labels"]["industryflow.io/profile"] == profile
        # The read-only profile runs the report server on its own image, landing on the reports.
        analytics = profile == "analytics"
        assert (spawner.environment.get("JUPYTERHUB_SINGLEUSER_APP") == "report_server.ReportServerApp") is analytics
        assert spawner.image == f"industryflow/notebook-{profile}:test"
        if analytics:
            assert spawner.default_url == "/reports"
    finally:
        os.environ.pop("NOTEBOOK_AUTHORING_ROLES", None)


def test_compose_chp_binds_only_the_platform_network_alias():
    """chp must listen on the alias only the platform network resolves, so the kernel network
    reaches the hub API and not chp. JupyterHub rebuilds its bind URL from ip/port/base_url, which
    once turned a configured host into "all interfaces"; this asserts the URL the app ends up with."""
    from jupyterhub.app import JupyterHub

    try:
        cfg = _load("docker", HUB_PUBLIC_URL="http://notebook-hub-public:8000", NOTEBOOK_BASE_URL="/jupyter/")
        assert JupyterHub(config=cfg).bind_url == "http://notebook-hub-public:8000/jupyter/"
    finally:
        os.environ.pop("HUB_PUBLIC_URL", None)
        os.environ.pop("NOTEBOOK_BASE_URL", None)


def test_kube_profile_drives_the_sibling_chp_and_listens_for_other_pods():
    try:
        cfg = _load("kube", CONFIGPROXY_API_URL="http://chp:8001", HUB_CONNECT_IP="hub-svc")
        assert cfg.JupyterHub.hub_ip == "0.0.0.0"
        assert cfg.JupyterHub.hub_connect_ip == "hub-svc"
        assert cfg.ConfigurableHTTPProxy.should_start is False
        assert cfg.ConfigurableHTTPProxy.api_url == "http://chp:8001"
    finally:
        os.environ.pop("CONFIGPROXY_API_URL", None)
        os.environ.pop("HUB_CONNECT_IP", None)


# --------------------------------------------------------------------------------------------------
# The SSO proxy side: both renderings (compose, Helm) send the secret, and on hub routes only —
# never on /user/ traffic, which reaches single-user servers where user code runs.
# --------------------------------------------------------------------------------------------------

import re  # noqa: E402

REPO = HUB_DIR.parents[1]
# The SSO proxy's one configuration; both deployments render it (the chart through files/).
SSO_FILES = {"sso": (HUB_DIR / "sso-nginx.conf").read_text()}
# The container's health server: a server block listening on loopback only, for its own probe.
_HEALTH_SERVER = re.compile(r"\n\s*# [^\n]*\n\s*server \{\n\s*listen 127\.0\.0\.1:\d+;.*?\n    \}\n", re.S)
# What the public reaches: the config without its loopback health server.
SSO_CONFIGS = {where: _HEALTH_SERVER.sub("\n", conf, count=1) for where, conf in SSO_FILES.items()}


def test_both_deployments_render_the_one_sso_configuration():
    """Compose mounts the file; the chart's ConfigMap is the file, through the chart's files/ link."""
    import yaml

    link = REPO / "deploy/helm/industryflow/files/sso-nginx.conf"
    assert link.is_symlink() and link.resolve() == (HUB_DIR / "sso-nginx.conf").resolve()
    chart = (REPO / "deploy/helm/industryflow/templates/notebook-hub.yaml").read_text()
    assert '.Files.Get "files/sso-nginx.conf"' in chart
    assert "location" not in chart, "the chart holds an nginx configuration of its own"
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["notebook-sso"]
    assert "./services/notebook_hub/sso-nginx.conf:/etc/nginx/templates/nginx.conf.template:ro" in compose["volumes"]


def _deployment_values(name):
    """The value each deployment gives the SSO proxy's ``name``: Compose's, and the chart's template text."""
    import yaml

    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["notebook-sso"]["environment"]
    chart = (REPO / "deploy/helm/industryflow/templates/notebook-hub.yaml").read_text()
    m = re.search(r"- name: %s\n\s+value: (.*)" % name, chart)
    return [str(compose[name]), m.group(1).strip().strip('"')]


def test_the_session_check_and_the_hub_are_reached_where_each_deployment_runs_them():
    verify, hub = _deployment_values("NOTEBOOK_SSO_VERIFY_URL"), _deployment_values("NOTEBOOK_SSO_HUB_URL")
    assert verify[0] == "http://api-gateway:8000/auth/verify" and "verifyPath" in verify[1]
    assert hub[0] == "http://notebook-hub-public:8000" and "$proxySvc" in hub[1]


def test_each_deployment_sets_exactly_the_variables_the_configuration_takes():
    """Both sides: a placeholder a deployment leaves unset renders empty, and nginx starts with a broken
    route; a variable set that no placeholder takes configures nothing."""
    import yaml

    taken = set(re.findall(r"\$\{(NOTEBOOK_[A-Z_]+)\}", SSO_FILES["sso"]))
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["notebook-sso"]["environment"]
    assert {k for k in compose if k.startswith("NOTEBOOK_")} == taken
    chart = (REPO / "deploy/helm/industryflow/templates/notebook-hub.yaml").read_text()
    sso = chart[chart.index("kind: Deployment\nmetadata:\n  name: {{ $ssoSvc }}"):]
    sso = sso[:sso.index("\n---")] if "\n---" in sso else sso
    assert set(re.findall(r"- name: (NOTEBOOK_[A-Z_]+)", sso)) == taken


@pytest.mark.parametrize("where", sorted(SSO_FILES))
def test_the_health_server_listens_on_loopback_for_its_probe_only(where):
    health = _HEALTH_SERVER.search(SSO_FILES[where])
    assert health, "no loopback health server"
    block = health.group(0)
    assert re.findall(r"listen ([^;]+);", block) == [re.search(r"listen (127\.0\.0\.1:\d+);", block).group(1)]
    assert set(re.findall(r"location (.*?) \{", block)) == {"= /healthz", "/"}
    assert re.search(r"location / \{ return 404; \}", block)
    assert "proxy_pass" not in block and "auth_request" not in block


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_the_sso_proxy_always_sets_the_secret_header_it_shares_with_the_hub(where):
    import identity as ident

    conf = SSO_CONFIGS[where]
    # Set unconditionally in the proxied location, so a client-supplied value is always replaced.
    assert re.search(r"proxy_set_header\s+%s\s+\$if_sso_proxy_secret;" % ident.HEADER_PROXY_SECRET, conf)
    assert '"10"    "${%s}";' % ident.PROXY_SECRET_ENV in conf


def _sso_maps(where, base="/jupyter/"):
    conf = SSO_CONFIGS[where]
    hub = re.search(r'map \$request_uri \$if_hub_route \{.*?"~(.*?)" 1;', conf, re.S).group(1)
    hub = hub.replace("${NOTEBOOK_BASE_URL}", base)
    ambiguous = re.search(r'map \$request_uri \$if_ambiguous_path \{.*?"~(.*?)" 1;', conf, re.S).group(1)
    # nginx turns \\ into \ inside a quoted string before it compiles the regex.
    return re.compile(hub), re.compile(ambiguous.replace("\\\\", "\\"))


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
@pytest.mark.parametrize("uri, sent", [
    ("/jupyter/hub/login?next=%2Fjupyter%2Fhub%2Fhome", True),
    ("/jupyter/hub/home", True),
    ("/jupyter/hub/api/users", True),
    ("/jupyter/user/u-1/lab", False),
    ("/jupyter/user/u-1/hub/login", False),
    ("/jupyter/hub/../user/u-1/lab", False),
    ("/jupyter/hub/%2e%2e/user/u-1/lab", False),
    ("/jupyter/hub/%2E%2E%2Fuser/u-1", False),
    ("/jupyter/hub//user/u-1", False),
    ("/jupyter/hub/..\\user/u-1", False),
    ("/jupyter/hub/x%5Cuser", False),
    ("/jupyter/hub%2Flogin", False),
    ("/hub/login", False),
])
def test_the_secret_is_sent_on_hub_routes_only(where, uri, sent):
    hub, ambiguous = _sso_maps(where)
    assert (bool(hub.search(uri)) and not ambiguous.search(uri)) is sent




def _server_user(where, uri, base="/jupyter/"):
    """$if_server_user for ``uri``, by the proxy's own map (the first matching regex wins)."""
    body = re.search(r"map \$request_uri \$if_server_user \{(.*?)\n\s*\}", SSO_CONFIGS[where], re.S).group(1)
    default = re.search(r'default "(.*?)";', body).group(1)
    for pattern, value in re.findall(r'"~(.*?)" (\S+);', body):
        pattern = pattern.replace("${NOTEBOOK_BASE_URL}", base)
        m = re.search(pattern.replace("\\\\", "\\"), uri)
        if m:
            return m.group(1) if value == "$1" else value.strip('"')
    return default


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
@pytest.mark.parametrize("uri, named", [
    ("/jupyter/user/u-1/lab", "u-1"),
    ("/jupyter/user/u-1", "u-1"),
    ("/jupyter/user/u-1?token=x", "u-1"),
    ("/jupyter/user/u-1/api/kernels/k/channels", "u-1"),
    ("/jupyter/user/u-1/../u-2/lab", "/"),
    ("/jupyter/user/u-1/./lab", "/"),
    ("/jupyter/user/u-1/%2e%2e/u-2/lab", "/"),
    ("/jupyter/user/u-1/..\\u-2/lab", "/"),
    ("/jupyter/user/u-1/a//b", "/"),
    ("/jupyter/user/u-1/files/notes..txt", "u-1"),
    ("/jupyter/user/u-1/lab?next=/../x", "u-1"),
    ("/jupyter/user//u-2/lab", "/"),
    ("/jupyter/user/", "/"),
    ("/jupyter/user%2Fu-2/lab", "/"),
    ("/jupyter/user", "/"),
    ("/jupyter/user/u%2D1/lab", "/"),
    ("/jupyter/%75ser/u-2/lab", "/"),
    ("/%6Aupyter/user/u-2/api/kernels", "/"),
    ("/jupyter%2Fuser/u-2/lab", "/"),
    ("/jupyter\\user/u-2/lab", "/"),
    ("//jupyter/user/u-2/lab", "/"),
    ("/jupyter/USER/u-2/lab", "/"),
    ("/favicon.ico", "/"),
    ("/jupyter/user/u-1/files/My%20Notebook.ipynb", "u-1"),
    ("/jupyter/user-redirect/lab", ""),
    ("/jupyter/hub/home", ""),
    ("/jupyter/hub/login?next=%2Fjupyter%2Fuser%2Fu-1", ""),
    ("/jupyter/hub/user/u-2/", ""),
    ("/jupyter/", ""),
    ("/jupyter", ""),
])
def test_a_user_route_names_the_server_it_reaches(where, uri, named):
    # The session check admits a /user/ request only for the verified user's own server: a server
    # accepts any hub cookie it once issued (issue #686). "/" names no account, so it is refused.
    assert _server_user(where, uri) == named


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_the_session_check_is_told_the_server_a_request_reaches(where):
    routes = (REPO / "services/api_gateway/routers/notebook_entry.py").read_text()
    header = re.search(r'^HEADER_SERVER_USER = "([^"]+)"', routes, re.M).group(1)
    verify = re.search(r"location = /_auth_verify \{(.*?)\n\s*\}\n", SSO_CONFIGS[where], re.S).group(1)
    assert re.search(r"proxy_set_header\s+%s\s+\$if_server_user;" % header, verify)


_PLATFORM_COOKIES = ("ACCESS_COOKIE", "CSRF_COOKIE", "REFRESH_COOKIE")


def _hub_cookie(where):
    """The Cookie header the proxy sends on, computed by its own chain of maps from $http_cookie to
    $if_hub_cookie (nginx regex maps: the first matching regex wins, else the default)."""
    conf = SSO_CONFIGS[where]
    maps = {src: (dst, body) for src, dst, body in
            re.findall(r"map \$(\w+) \$(\w+) \{(.*?)\n\s*\}", conf, re.S)}
    chain, source = [], "http_cookie"
    while True:
        dst, body = next(((d, b) for s_, (d, b) in maps.items() if s_ == source and d.startswith("if_cookie_")
                          or s_ == source and d == "if_hub_cookie"), (None, None))
        if dst is None:
            break
        pattern, value = re.search(r'"~(.*?)" "(.*?)";', body).groups()
        chain.append((re.compile(pattern), value))
        if dst == "if_hub_cookie":
            break
        source = dst
    assert len(chain) >= 5, f"{where}: the cookie chain was not read ({len(chain)} maps)"

    def send(header):
        for pattern, value in chain:
            m = pattern.match(header)
            if m:
                header = re.sub(r"\$(\d)", lambda g: m.group(int(g.group(1))), value)
        return header
    return send


def _cookie_names():
    gateway = "\n".join(p.read_text() for p in (REPO / "services/api_gateway").rglob("*.py"))
    names = dict(re.findall(r'^(ACCESS_COOKIE|CSRF_COOKIE|REFRESH_COOKIE) = "([^"]+)"', gateway, re.M))
    assert set(names) == set(_PLATFORM_COOKIES), names
    nb = re.search(r'^SESSION_COOKIE = "([^"]+)"', (REPO / "services/api_gateway/notebook_entry.py").read_text(), re.M)
    return [names[n] for n in _PLATFORM_COOKIES], nb.group(1)


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_the_proxy_sends_the_hub_no_platform_cookie(where):
    # ADR-0014 dec 5, ADR-0048 dec 2: no platform cookie and not the notebook session's reaches the hub;
    # chp hands /user/ traffic, cookies included, to the single-user server where user code runs.
    conf = SSO_CONFIGS[where]
    assert re.search(r"proxy_set_header\s+Cookie\s+\$if_hub_cookie;", conf)
    platform, nb = _cookie_names()
    send = _hub_cookie(where)
    hub = "jupyterhub-session-id=s; _xsrf=x"
    ours = [f"{n}=v{i}" for i, n in enumerate([*platform, nb])]
    import itertools
    for order in itertools.permutations([*ours, hub]):
        for sep in ("; ", ";"):
            sent = send(sep.join(order))
            assert not any(c.split("=")[0] + "=" in sent.replace(hub, "") for c in ours), (order, sent)
            assert sent.replace(";", "; ").replace(";  ", "; ").strip("; ") in (hub, hub.replace("; ", ";")), (order, sent)
    assert send("; ".join(ours)) == ""
    assert send(hub) == hub
    assert send(f"x{platform[0]}=keep; {hub}") == f"x{platform[0]}=keep; {hub}"


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_a_second_cookie_of_a_platform_name_refuses_the_request(where):
    # Script on the notebook origin can plant a same-named cookie with another Path; the browser then
    # sends both, and the strip removes one. What is left refuses the request instead of reaching the
    # single-user server.
    conf = SSO_CONFIGS[where]
    body = re.search(r"map \$if_hub_cookie \$if_platform_cookie_left \{(.*?)\n\s*\}", conf, re.S).group(1)
    left = re.compile(re.search(r'"~(.*?)" 1;', body).group(1))
    hub_loc = re.search(r"\n        location / \{(.*?)\n        \}", conf, re.S).group(1)
    assert re.search(r"if \(\$if_platform_cookie_left\) \{\s*return 400;", hub_loc)
    platform, nb = _cookie_names()
    send = _hub_cookie(where)
    hub = "jupyterhub-session-id=s; _xsrf=x"
    for name in [*platform, nb]:
        assert left.search(send(f"{name}=planted; {hub}; {name}=real")), name
        assert left.search(send(f"{hub};{name}=a;{name}=b")), name
        assert not left.search(send(f"{name}=one; {hub}")), name
    assert not left.search(send(hub))
    assert not left.search("xif_access=keep; " + hub)


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_the_session_check_reads_the_notebook_session_only(where):
    # ADR-0048 dec 2: a platform cookie that reaches the notebook origin is honoured nowhere there.
    conf = SSO_CONFIGS[where]
    platform, nb = _cookie_names()
    verify = re.search(r"location = /_auth_verify \{(.*?)\n\s*\}", conf, re.S).group(1)
    assert re.search(r"proxy_set_header\s+Cookie\s+\$if_notebook_session;", verify)
    body = re.search(r"map \$http_cookie \$if_notebook_session \{(.*?)\n\s*\}", conf, re.S).group(1)
    pattern, value = re.search(r'"~(.*?)" "(.*?)";', body).groups()
    m = re.compile(pattern).search(f"{platform[0]}=tok; {nb}=h1; {platform[1]}=c")
    assert re.sub(r"\$(\d)", lambda g: m.group(int(g.group(1))), value) == f"{nb}=h1"
    assert not re.compile(pattern).search(f"{platform[0]}=tok; x{nb}=h1")


@pytest.mark.parametrize("where", sorted(SSO_CONFIGS))
def test_the_one_public_entry_is_the_ticket_exchange(where):
    # ADR-0014 dec 6, ADR-0048 dec 3: POST only, to the gateway's exchange, with the Host the browser
    # used and no cookie; every other path passes the session check.
    conf = SSO_CONFIGS[where]
    enter = re.search(r"location = /enter \{(.*?)\n        \}", conf, re.S).group(1)
    assert "limit_except POST { deny all; }" in enter
    assert "set $entry ${NOTEBOOK_SSO_ENTRY_URL};" in enter
    for value in _deployment_values("NOTEBOOK_SSO_ENTRY_URL"):
        assert "/auth/notebook-entry" in value, value
    assert re.search(r'proxy_set_header\s+Host\s+\$http_host;', enter)
    assert re.search(r'proxy_set_header\s+Cookie\s+"";', enter)
    hub = re.search(r"\n        location / \{(.*?)\n        \}", conf, re.S).group(1)
    assert re.search(r"auth_request /_auth_verify;", hub)
    locations = set(re.findall(r"\n        location (.*?) \{", conf))
    assert locations == {"= /_auth_verify", "= /enter", "= /logout", "= /", "/", "@no_session"}, locations


def test_the_hub_is_framed_by_the_platform_origin_only():
    # ADR-0048 dec 5, ADR-0014 dec 6: the hub and every single-user server.
    cfg = _load("docker")
    csp = "frame-ancestors https://app.example.com"
    assert cfg.JupyterHub.tornado_settings["headers"]["Content-Security-Policy"] == csp
    assert any(csp in a for a in cfg.Spawner.args), cfg.Spawner.args


@pytest.mark.parametrize("platform, notebook", [
    (None, "https://nb.example.com"),
    ("https://app.example.com", None),
    ("https://app.example.com", "https://app.example.com"),
    ("https://app.example.com", "https://APP.example.com:443/"),
    ("https://app.example.com:3443", "https://app.example.com:3443"),
    ("https://app.example.com", "https://nb.example.com/jupyter/"),
])
def test_the_hub_does_not_start_without_a_distinct_notebook_origin(platform, notebook):
    # ADR-0048 dec 6.
    with pytest.raises(ValueError, match="ADR-0048"):
        _load("docker", NOTEBOOK_PLATFORM_ORIGIN=platform, NOTEBOOK_ORIGIN=notebook)


# --- reclaim of a deleted tenant's volumes (ADR-0020 dec 6) ---

RECLAIM_ENV = {"NOTEBOOK_RECLAIM_DB_HOST": "timescaledb", "NOTEBOOK_RECLAIM_DB_PASSWORD": "reclaim-secret"}


@pytest.mark.parametrize("profile", ["kube", "docker"])
def test_the_reclaim_service_runs_only_with_its_database_identity(profile):
    try:
        assert "volume-reclaim" not in [s["name"] for s in _load(profile).JupyterHub.services]
        cfg = _load(profile, **RECLAIM_ENV)
    finally:
        for key in RECLAIM_ENV:
            os.environ.pop(key, None)
    [service] = [s for s in cfg.JupyterHub.services if s["name"] == "volume-reclaim"]
    # Its environment is its own settings and how the hub names volumes: none of the hub's other secrets.
    assert service["environment"] == {**RECLAIM_ENV, "NOTEBOOK_RECLAIM_SPAWNER": profile,
                                      "NOTEBOOK_RECLAIM_VOLUME_TEMPLATE": "industryflow-nb-{username}"}
    [role] = [r for r in cfg.JupyterHub.load_roles if r["name"] == "volume-reclaim"]
    assert role["services"] == ["volume-reclaim"] and role["scopes"] == ["delete:users"]


def test_kube_deletes_the_users_claim_by_the_one_name_it_mounts():
    cfg, ns = _load_ns("kube")
    assert cfg.KubeSpawner.pvc_name_template == ns["NB_VOLUME_TEMPLATE"]
    assert cfg.KubeSpawner.delete_pvc is True


def test_docker_removes_the_users_volume_when_the_hub_deletes_the_user():
    import asyncio
    import logging

    from docker.errors import NotFound

    cfg, ns = _load_ns("docker")
    delete_forever = cfg.JupyterHub.spawner_class.delete_forever
    removed = []

    class Spawner:
        log = logging.getLogger("test")
        user = type("U", (), {"name": "u1"})()
        missing = False

        def format_volume_name(self, template, spawner):
            return template.format(username="u1")

        async def docker(self, method, *args, **kwargs):
            if method == "containers":
                return []
            if self.missing:
                raise NotFound("no such volume")
            removed.append((method, *args))

    asyncio.run(delete_forever(Spawner()))
    assert removed == [("remove_volume", ns["NB_VOLUME_TEMPLATE"].format(username="u1"))]
    gone = Spawner()
    gone.missing = True
    asyncio.run(delete_forever(gone))  # an absent volume is already reclaimed


def test_docker_removes_a_container_still_mounting_the_deleted_users_volume():
    """Docker refuses to remove a volume in use (409), and the hub swallows that error."""
    import asyncio
    import logging

    cfg, ns = _load_ns("docker")
    delete_forever = cfg.JupyterHub.spawner_class.delete_forever
    volume = ns["NB_VOLUME_TEMPLATE"].format(username="u1")
    calls = []

    class Spawner:
        log = logging.getLogger("test")
        user = type("U", (), {"name": "u1"})()
        mounted = {"c0ffee000000": volume}

        def format_volume_name(self, template, spawner):
            return template.format(username="u1")

        async def docker(self, method, *args, **kwargs):
            calls.append((method, args, kwargs))
            if method == "containers":
                return [{"Id": cid} for cid, v in self.mounted.items() if v == kwargs["filters"]["volume"]]
            if method == "remove_container":
                self.mounted.pop(args[0])
            if method == "remove_volume" and volume in self.mounted.values():
                raise RuntimeError("409 volume is in use")

    asyncio.run(delete_forever(Spawner()))
    assert [(m, a) for m, a, _ in calls] == [
        ("containers", ()), ("remove_container", ("c0ffee000000",)), ("remove_volume", (volume,))]
    assert calls[1][2] == {"force": True}


def test_a_spawn_over_the_tenants_cap_is_refused_before_anything_is_minted(monkeypatch):
    """ADR-0049 dec 3: the start is refused, naming the cap, and no capability is minted for it."""
    from tornado import web

    _, ns, store = _hub()
    monkeypatch.setattr(ns["quota"], "DEFAULT", 1)
    tenant = str(uuid.uuid4())
    running = _Spawner(_User("u-1", tenant))
    asking = _Spawner(_User("u-2", tenant))
    asking.user.settings["users"].update(running.user.settings["users"])
    running.user.spawners[""] = running
    with pytest.raises(web.HTTPError) as refused:
        _spawn(ns, asking)
    assert refused.value.status_code == 429 and "1 notebook environment" in refused.value.log_message
    # The page the user gets names the cap: JupyterHub's failed-start page shows only what this gives.
    from jupyterhub.utils import format_exception
    shown, _html = format_exception(refused.value, only_jupyterhub=True)
    assert shown and "1 notebook environment" in shown
    assert _handles(store) == set()
    # Its stop, which JupyterHub runs after a failed start, records no stop of an environment that
    # never started (ADR-0042).
    before = _events(store)
    asyncio.run(ns["revoke_server_capabilities"](asking))
    assert _events(store) == before


@pytest.mark.parametrize("name", BUDGET + ["NOTEBOOK_CGROUP_PARENT"])
def test_a_docker_hub_without_its_part_of_the_budget_does_not_start(name):
    """ADR-0018 dec 6, ADR-0050 dec 5: on a Docker host the pool, its swap, its cgroup and each profile's
    guarantee are derived from the host and the measured sessions (scripts/host-memory.py)."""
    for missing in (None, "", "-1", "1.5G") if name in BUDGET else (None, ""):
        with pytest.raises(RuntimeError, match=name):
            _load_ns("docker", **{name: missing})
    if name.endswith("_GUARANTEE_MIB"):
        # A pod's request is its profile's guarantee on Kubernetes too.
        with pytest.raises(RuntimeError, match=name):
            _load_ns("kube", **{name: None})
        return
    # Kubernetes places a pod by its request: the hub keeps no pool of its own there.
    kube = _load_ns("kube", **{name: None})[1]
    assert kube["NOTEBOOK_SHARE"] is None and kube["NOTEBOOK_SWAP_SHARE"] is None


def test_a_session_may_grow_into_the_whole_pool():
    """ADR-0050 dec 5: on a Docker host a session has no size. Its memory limit is the whole pool and its swap
    the pool's, its reservation its profile's measured guarantee, and it runs in the pool's cgroup, which
    bounds the sessions together; a larger pool gives each session more room. On Kubernetes the profile's
    memory is its request and its limit."""
    mib = 1024 * 1024
    for share in ("2048", "65536"):
        ns = _load_ns("docker", NOTEBOOK_MEMORY_SHARE_MIB=share)[1]
        assert ns["profile_memory"]("authoring") == (627 * mib, int(share) * mib)
        assert ns["profile_memory"]("analytics") == (72 * mib, int(share) * mib)
    cfg, ns, store = _load_ns("docker", NOTEBOOK_MEMORY_SHARE_MIB="2048", NOTEBOOK_SWAP_SHARE_MIB="1000") + (_store(),)
    ns["_STORE"] = store
    user = _User("author", str(uuid.uuid4()), role="engineer")
    user.settings["users"] = {"author": user}
    spawner = _Spawner(user)
    spawner.extra_host_config = dict(cfg.DockerSpawner.extra_host_config)
    user.spawners[""] = spawner
    _spawn(ns, spawner)
    assert spawner.mem_limit == 2048 * mib and spawner.guarantee == 627 * mib
    host = spawner.extra_host_config
    assert host["cgroup_parent"] == "industryflow-notebooks.slice"
    assert host["memswap_limit"] == (2048 + 1000) * mib and host["mem_reservation"] == 627 * mib
    # The hub's containment settings are kept.
    assert host["cap_drop"] == ["ALL"]
    kube = _load_ns("kube")[1]
    assert kube["profile_memory"]("authoring") == (627 * mib, None)
    assert kube["profile_memory"]("analytics") == (72 * mib, None)


def test_on_kubernetes_a_session_is_guaranteed_its_need_and_limited_by_the_notebook_quota():
    """ADR-0050 dec 5, 7; ADR-0018 dec 6: the pod's request is its profile's guarantee, its limit the notebook
    quota read as it starts, and it carries the PriorityClass the quota counts."""
    _, ns, store = _load_ns("kube") + (_store(),)
    ns["_STORE"] = store
    user = _User("author", str(uuid.uuid4()), role="engineer")
    user.settings["users"] = {"author": user}
    spawner = _Spawner(user)
    user.spawners[""] = spawner
    _spawn(ns, spawner)
    assert spawner.mem_guarantee == 627 * 1024 * 1024 and spawner.mem_limit == KUBE_POOL
    assert spawner.priority_class_name == "industryflow-notebooks"


def test_on_kubernetes_a_pool_the_hub_cannot_read_refuses_the_start():
    """ADR-0018 dec 6: no session starts without its pool, and the user is told why."""
    from jupyterhub.utils import format_exception
    from tornado import web

    _, ns, store = _load_ns("kube") + (_store(),)
    ns["_STORE"] = store

    async def no_pool(spawner):
        raise ns["notebook_quota"].NoPool("the notebook quota x/y holds no memory yet")

    ns["kube_pool"] = no_pool
    user = _User("author", str(uuid.uuid4()), role="engineer")
    user.settings["users"] = {"author": user}
    spawner = _Spawner(user)
    user.spawners[""] = spawner
    with pytest.raises(web.HTTPError) as refused:
        _spawn(ns, spawner)
    shown, _html = format_exception(refused.value, only_jupyterhub=True)
    assert refused.value.status_code == 503 and "memory pool is not set" in shown
    assert not getattr(spawner, "_quota_admitted", False) and spawner._quota_refused


@pytest.mark.parametrize("name", ["NOTEBOOK_QUOTA_NAME", "NOTEBOOK_PRIORITY_CLASS"])
def test_a_kubernetes_hub_without_its_quota_does_not_start(name):
    for missing in (None, ""):
        with pytest.raises(RuntimeError, match="NOTEBOOK_QUOTA_NAME and NOTEBOOK_PRIORITY_CLASS"):
            _load_ns("kube", **{name: missing})


def test_a_start_is_admitted_only_while_its_memory_fits_the_notebook_share():
    """ADR-0018 dec 6: the pool counts every tenant's guarantees; a start the pool cannot guarantee is
    refused, naming why, before anything is minted, and holds no place."""
    from jupyterhub.utils import format_exception
    from tornado import web

    # 1300 MiB: an authoring environment is guaranteed 627, an analytics one 72.
    cfg, ns, store = _load_ns("docker", NOTEBOOK_MEMORY_SHARE_MIB="1300") + (_store(),)
    ns["_STORE"] = store
    users = {}

    def asking(name, role):
        user = _User(name, str(uuid.uuid4()), role=role)
        users[name] = user
        for u in users.values():
            u.settings["users"] = users
        spawner = _Spawner(user)
        spawner.extra_host_config = dict(cfg.DockerSpawner.extra_host_config)
        user.spawners[""] = spawner
        return spawner

    author, viewer = asking("author", "engineer"), asking("viewer-1", "observer")
    _spawn(ns, author)
    _spawn(ns, viewer)
    assert author._quota_admitted and viewer._quota_admitted
    second = asking("author-2", "engineer")
    with pytest.raises(web.HTTPError) as refused:
        _spawn(ns, second)
    shown, _html = format_exception(refused.value, only_jupyterhub=True)
    assert refused.value.status_code == 429
    assert "1300 MiB for notebook environments is held" in shown and "needs 627 MiB" in shown
    # No other tenant's use reaches the user's page.
    assert "699" not in shown
    assert not second._quota_admitted
    second.active = False
    # A stopped environment frees its place.
    viewer.active = False
    _spawn(ns, asking("author-3", "engineer"))


def test_a_servers_memory_limit_outlives_a_hub_restart():
    """ADR-0018 dec 6: a restarted hub rebuilds each running server's spawner from its saved state; the
    guarantee it was admitted with is in that state, so the pool still counts it, and a server started
    before the pool counts its whole memory limit. The Docker host's spawner class itself; the Kubernetes one
    is not built here (it would reach a cluster), and keeps no pool to count."""
    cfg, ns = _load_ns("docker")
    cls = cfg.JupyterHub.spawner_class
    user = _User("author", str(uuid.uuid4()), role="engineer")
    user.id, user.url = 1, "/user/author/"
    started = cls(user=user, config=cfg)
    started.guarantee = 627 * 1024 * 1024
    state = started.get_state()
    assert state[ns["GUARANTEE_STATE"]] == 627 * 1024 * 1024
    rebuilt = cls(user=user, config=cfg)
    assert not getattr(rebuilt, "guarantee", 0)
    rebuilt.load_state(state)
    assert rebuilt.guarantee == 627 * 1024 * 1024
    before_pool = cls(user=user, config=cfg)
    before_pool.load_state({ns["MEM_LIMIT_STATE"]: 4096 * 1024 * 1024})
    assert before_pool.guarantee == 4096 * 1024 * 1024


def test_a_host_the_platform_fills_refuses_every_start_naming_why():
    """ADR-0018 dec 6: a notebook pool of 0 is a pool, not an error: the hub starts and refuses every start
    before anything is minted, and no start runs unlimited."""
    from jupyterhub.utils import format_exception
    from tornado import web

    _, ns, store = _load_ns("docker", NOTEBOOK_MEMORY_SHARE_MIB="0") + (_store(),)
    ns["_STORE"] = store
    assert ns["NOTEBOOK_SHARE"] == 0
    user = _User("author", str(uuid.uuid4()), role="engineer")
    spawner = _Spawner(user)
    user.spawners[""] = spawner
    with pytest.raises(web.HTTPError) as refused:
        _spawn(ns, spawner)
    shown, _html = format_exception(refused.value, only_jupyterhub=True)
    assert refused.value.status_code == 429 and "none for notebook environments" in shown
    assert not spawner._quota_admitted and spawner.mem_limit is None
