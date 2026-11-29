-- SPDX-FileCopyrightText: 2026 The IndustryFlow contributors
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

-- migration-kind: migration

-- Migration: raise ml_service_user's connection limit (existing deployments).
--
-- Each ml-service-api process opens an asyncpg pool of at most 4, and the chart's autoscaler may run
-- 4 replicas: 16 connections, over the limit of 10, so a scaled-out deployment was refused with
-- "too many connections for role". The process count follows the measured processor time
-- (ADR-0050 dec 9); tests/config_guards/test_ml_service_connection_budget.py holds the footprint within it. Idempotent.

ALTER ROLE ml_service_user CONNECTION LIMIT 20;
