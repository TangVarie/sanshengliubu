-- 三省六部 Prompt Engineering System — Supabase Schema
-- Run this in the Supabase SQL Editor (https://supabase.com/dashboard → SQL Editor)
--
-- This schema is idempotent (IF NOT EXISTS on every object), so re-running
-- is safe and will only add what's missing. Existing installs upgrading
-- across versions can re-run this file instead of hunting individual
-- migration scripts — though migration files under db/migrations/ are
-- still kept for reference and as minimal targeted alternatives.

-- 项目表
CREATE TABLE IF NOT EXISTS projects (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name TEXT NOT NULL,
    status TEXT DEFAULT 'draft',           -- draft | running | completed | failed
    task_type TEXT DEFAULT 'new_system',   -- new_system | iteration | extension
    brief JSONB,                           -- 太子产出的结构化 brief
    free_text TEXT,                        -- 用户原始输入
    base_project_id UUID REFERENCES projects(id) ON DELETE SET NULL,  -- 迭代关联；父项目删除后保留子项目但断开引用
    created_by TEXT DEFAULT 'default',
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- 流水线运行记录
CREATE TABLE IF NOT EXISTS pipeline_runs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id UUID NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    status TEXT DEFAULT 'running',         -- pending | running | completed | failed | paused_for_review | needs_revision
    started_at TIMESTAMPTZ DEFAULT now(),
    completed_at TIMESTAMPTZ,
    total_tokens INTEGER DEFAULT 0,
    total_cost_usd NUMERIC(10,4) DEFAULT 0,
    heartbeat_at TIMESTAMPTZ,              -- 后台线程周期续期;停跳=进程已死,供 reaper 收割僵尸 running
    queued_action TEXT,                    -- worker 队列:start | resume | resume_preclaimed(migration 007)
    created_at TIMESTAMPTZ DEFAULT now()
);
-- 升级路径:老库补列(见 reference_samples 同款惯例)。每次给 pipeline_runs
-- 加新列都要在这里补一行 ALTER,否则老部署 select/update 会 42703。
ALTER TABLE pipeline_runs
    ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS queued_action TEXT;

-- 各环节执行日志
CREATE TABLE IF NOT EXISTS stage_logs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    stage_name TEXT NOT NULL,              -- crown_prince | secretariat | chancellery_1 | ...
    status TEXT DEFAULT 'pending',         -- pending | running | completed | failed | skipped
    input_data JSONB,
    output_data JSONB,
    model_used TEXT,
    tokens_used INTEGER DEFAULT 0,
    duration_seconds NUMERIC(8,2),
    human_intervention JSONB,              -- 人工介入内容 (nullable)
    error_message TEXT,
    created_at TIMESTAMPTZ DEFAULT now(),
    updated_at TIMESTAMPTZ DEFAULT now()
);

-- 最终产出
CREATE TABLE IF NOT EXISTS outputs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id UUID NOT NULL REFERENCES pipeline_runs(id) ON DELETE CASCADE,
    prompt_system JSONB NOT NULL,          -- 完整 prompt 系统
    final_review JSONB,                    -- 终审报告
    version INTEGER DEFAULT 1,
    created_at TIMESTAMPTZ DEFAULT now()
);

-- 索引
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_project ON pipeline_runs(project_id);
CREATE INDEX IF NOT EXISTS idx_pipeline_runs_status ON pipeline_runs(status);
CREATE INDEX IF NOT EXISTS idx_stage_logs_run ON stage_logs(run_id);
CREATE INDEX IF NOT EXISTS idx_stage_logs_stage ON stage_logs(stage_name);
-- Composite covers the hot path in resume/revise/cell-recovery: filter
-- by (run_id, stage_name) to skip stages already completed. Single-column
-- indexes above would still work but postgres prefers the composite for
-- this exact query shape. Added in v0.10.0.
CREATE INDEX IF NOT EXISTS idx_stage_logs_run_stage ON stage_logs(run_id, stage_name);
-- outputs(run_id) 必须唯一(审计 COR-007/013):save_output 用原子
-- upsert(on_conflict=run_id),一 run 一产出。老库若有历史重复行,先清掉
-- (保留每个 run_id 最新一行)再建唯一索引;老的普通索引被唯一索引取代。
DELETE FROM outputs o
USING outputs o2
WHERE o.run_id = o2.run_id
  AND o.id <> o2.id
  AND (o.created_at < o2.created_at
       OR (o.created_at = o2.created_at AND o.id < o2.id));
CREATE UNIQUE INDEX IF NOT EXISTS idx_outputs_run_id_unique ON outputs (run_id);
DROP INDEX IF EXISTS idx_outputs_run;

-- 参考爆文样本库
CREATE TABLE IF NOT EXISTS reference_samples (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title TEXT NOT NULL DEFAULT '未命名样本',
    source_type TEXT DEFAULT 'screenshot',  -- screenshot | text | url | pack
    content_text TEXT,                       -- legacy: OCR'd text or user-pasted
    analysis JSONB,                          -- legacy: Gemini screenshot analysis
    image_url TEXT,                          -- legacy: Supabase storage URL
    tags TEXT[] DEFAULT '{}',                -- legacy: user tags
    -- v2 "证据包" fields (migration 005) — 封面+标题+正文+评论区 四位一体
    post_title TEXT,                         -- 原帖标题
    post_body TEXT,                          -- 原帖正文
    cover_image_b64 TEXT,                    -- 封面 base64(支持视觉分析)
    top_comments JSONB DEFAULT '[]'::jsonb,  -- [{text, likes?}, ...]
    platform TEXT,                           -- 小红书 / 抖音 / B站 / ...
    category TEXT,                           -- 护肤 / 食品 / 3C / ...
    ai_analysis JSONB,                       -- 太子式分析(vibe_tags/hook/tone/comment_dna)
    quality_score INTEGER DEFAULT 0,         -- A/B 反馈加权(可选)
    source_truth_vault_note_id TEXT,         -- truth-vault sync 来源 note id;非 TV-synced 行为 NULL
    created_by TEXT DEFAULT 'default',
    created_at TIMESTAMPTZ DEFAULT now()
);

-- ⚠ schema.sql 升级路径补丁:CREATE TABLE IF NOT EXISTS 对已存在的表是
-- no-op,新增列必须通过 ALTER TABLE 单独补,否则下面的 index 会因列不
-- 存在报 42703。每次给 reference_samples 加新列时都要在 CREATE TABLE 块
-- 和 CREATE INDEX 块之间补一行 ALTER。
-- 审计 COR-013:此前这里只补了 source_truth_vault_note_id 一列——
-- migration 002 时代的老表重跑 schema.sql 时,v2 八列全缺,
-- idx_reference_samples_platform_category 直接 42703,README 的"重跑
-- 不会报错、只会补齐"承诺被证伪。现在把 v2 全部列补进升级路径。
ALTER TABLE reference_samples
    ADD COLUMN IF NOT EXISTS post_title     TEXT,
    ADD COLUMN IF NOT EXISTS post_body      TEXT,
    ADD COLUMN IF NOT EXISTS cover_image_b64 TEXT,
    ADD COLUMN IF NOT EXISTS top_comments   JSONB DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS platform       TEXT,
    ADD COLUMN IF NOT EXISTS category       TEXT,
    ADD COLUMN IF NOT EXISTS ai_analysis    JSONB,
    ADD COLUMN IF NOT EXISTS quality_score  INTEGER DEFAULT 0,
    ADD COLUMN IF NOT EXISTS source_truth_vault_note_id TEXT;

CREATE INDEX IF NOT EXISTS idx_reference_samples_created
    ON reference_samples(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_reference_samples_platform_category
    ON reference_samples(platform, category);
CREATE INDEX IF NOT EXISTS idx_reference_samples_quality
    ON reference_samples(quality_score DESC, created_at DESC);
-- TV sync 幂等性:同一 truth-vault note 重复 sync 不产生重复 pack。
-- Partial index — 只对 TV-synced 行强制唯一,自建 pack(IS NULL)不受影响。
CREATE UNIQUE INDEX IF NOT EXISTS idx_reference_samples_tv_note_id_unique
    ON reference_samples(source_truth_vault_note_id)
    WHERE source_truth_vault_note_id IS NOT NULL;

-- ════════════════════════════════════════════════════════════════════
-- 2026-05-22 audit R-019: 本块代码假设【单租户运营】——所有登录到同一
-- 个 Supabase project 的用户共享同一份数据,没有 workspace 级隔离。
--
-- 适合: 个人 / 单工作室自用, 数据互见不是问题。
-- 不适合: 多客户/品牌共用、合规审计、需要 workspace 边界的场景。
--
-- 如果你需要多租户隔离, 请改跑姐妹仓 truth-vault 提供的迁移:
--     sanshengliubu-patches/005_multi_tenant_workspaces.sql
-- 它会把 workspace_id 列加到所有主表 + 开启 RLS + 加 policy + 同步
-- auth.users 到默认 workspace。**先在 staging 验证, 再上生产。**
--
-- 如果你不确定走哪条路线, 默认就停在单租户。改这块代码前请先看 README。
-- ════════════════════════════════════════════════════════════════════
-- 开 RLS(不加 policy): 生产上这 5 张表 2026-10-09 起开着 RLS, 授权以姐妹仓 truth-vault 的
-- schemas/security_rls_public_ssll_tables.sql 和 schemas/security_drop_ssll_authenticated_read.sql 为准。
-- 三省六部只用 service_role(不受 RLS 管)读写。原来这里是 DISABLE, 重跑本文件会把生产上的 RLS 悄悄关掉,
-- 已改成 ENABLE; 别再改回去。
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE pipeline_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE stage_logs ENABLE ROW LEVEL SECURITY;
ALTER TABLE outputs ENABLE ROW LEVEL SECURITY;
ALTER TABLE reference_samples ENABLE ROW LEVEL SECURITY;
