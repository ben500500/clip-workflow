import logging

import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings

logger = logging.getLogger(__name__)


engine = create_async_engine(
    settings.DATABASE_URL,
    echo=settings.DEBUG,
    pool_size=20,
    max_overflow=10,
    pool_pre_ping=True,
    pool_timeout=30,
    pool_recycle=3600,
    connect_args={
        "server_settings": {
            "statement_timeout": "30000",  # 30s
        }
    },
)

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    """Dependency that provides an async database session."""
    async with async_session_factory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def init_db():
    """Create all tables."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    # 对已存在的老表补充新增列（create_all 不会为已存在的表加列）
    await _apply_compat_migrations()
    await _ensure_autoclip_runs_table()
    await _backfill_data_scope()
    await _backfill_drama_theaters()
    # 钩子原型字典（11-04 拍板①）：新表 asset_categories 由 create_all 建，初始 7 行在这里种
    await _seed_asset_categories()
    # wechat_download 独立包（并入形态）：确保其独立表存在（幂等）
    await _ensure_wechat_download_tables()
    # P1 防御：空闲事务超时自动回滚（防事务泄漏占锁 autoclip_runs）
    await _enforce_idle_in_transaction_timeout()


async def _enforce_idle_in_transaction_timeout():
    """固化 idle_in_transaction_session_timeout=60s（幂等、尽力而为）。

    根因（Issue #219）：autoclip 某接口在事务内 SELECT 后未 commit/rollback 就把
    连接归还连接池，连接以 idle in transaction 悬挂并持有 autoclip_runs 表级
    RowExclusiveLock，挡死 worker-selection 的 UPDATE。把该 GUC 固化到服务端，
    悬挂事务最迟 60s 被 PG 自动回滚，作为代码修复的防御层。
    采用目录级 ALTER ROLE（基于 pg_authid / pg_db_role_setting 系统目录）：
    - 不受 postgresql.conf 缺少 include 'postgresql.auto.conf' 的影响（Issue #163）；
    - 必定生效、容器重建后保留、新连接即时继承，无需 reload。
    """
    try:
        async with engine.begin() as conn:
            await conn.execute(
                sqlalchemy.text(
                    "ALTER ROLE clipworkflow SET "
                    "idle_in_transaction_session_timeout = '60s'"
                )
            )
    except Exception as e:
        # 权限不足或非 PG 环境时静默降级，不阻断服务启动
        logger.warning(
            "enforce idle_in_transaction_session_timeout 失败（降级）: %s", e
        )


async def _backfill_data_scope():
    """数据隔离：为存量用户回填 data_scope（按角色默认值，幂等）。

    - admin/material/publisher → all（可见全部素材）
    - operator → own（仅自己创建的素材）
    """
    try:
        async with engine.begin() as conn:
            await conn.execute(
                sqlalchemy.text("""
                    UPDATE users
                    SET data_scope = CASE
                        WHEN role IN ('admin', 'material', 'publisher') THEN 'all'
                        ELSE 'own'
                    END
                    WHERE data_scope IS NULL OR data_scope = ''
                """)
            )
            # 项目中 created_by 为空时回填（旧库升级：按角色默认归属不可知，统一置空即可，
            # 运营专员可见范围依赖其创建的素材；这里不猜测归属）
    except Exception as e:
        logging.getLogger(__name__).warning("Failed to backfill data_scope: %s", e)


async def _backfill_drama_theaters():
    """剧目 ↔ 剧场多对多回填（幂等，ISSUE #142）。

    新表 `drama_theaters` 由 create_all 自动创建；此处把存量 `dramas.theater_id`
    （一剧一场时期遗留）回填进关联表，保证老库升级后多剧场关系可用。
    同时兜底建表（老库 create_all 不建新表的场景）。
    """
    try:
        from sqlalchemy import inspect as sa_inspect
        async with engine.begin() as conn:
            has_table = await conn.run_sync(
                lambda sync_conn: sa_inspect(sync_conn).has_table("drama_theaters")
            )
            if not has_table:
                await conn.execute(
                    sqlalchemy.text("""
                        CREATE TABLE IF NOT EXISTS drama_theaters (
                            id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                            drama_id UUID NOT NULL REFERENCES dramas(id) ON DELETE CASCADE,
                            theater_id UUID NOT NULL REFERENCES theaters(id) ON DELETE CASCADE,
                            created_at TIMESTAMP NOT NULL DEFAULT now(),
                            CONSTRAINT uq_drama_theater UNIQUE (drama_id, theater_id)
                        )
                    """)
                )
            await conn.execute(
                sqlalchemy.text("""
                    INSERT INTO drama_theaters (id, drama_id, theater_id, created_at)
                    SELECT gen_random_uuid(), d.id, d.theater_id, now()
                    FROM dramas d
                    WHERE d.theater_id IS NOT NULL
                      AND NOT EXISTS (
                          SELECT 1 FROM drama_theaters dt
                          WHERE dt.drama_id = d.id AND dt.theater_id = d.theater_id
                      )
                """)
            )
    except Exception as e:
        logging.getLogger(__name__).warning("backfill drama_theaters 失败（降级）: %s", e)


async def ensure_default_asset_categories(session: AsyncSession) -> int:
    """钩子原型字典种入（11-04 拍板①）：**按 name 幂等补插缺失项**。

    为什么不硬灌：字典是运营可改的（admin 能改 sort/说明、能下线），启动时若无脑
    覆盖会把他们改的东西冲掉。所以只补"名字还不存在"的行，已存在的绝不碰。

    为什么走 ORM 不走裸 SQL：本仓库部署只 `create_all` + `stamp`，但集成测试跑的是
    SQLite 临时库并直接调本函数；`gen_random_uuid()` 那种 PG 专有写法在测试里会炸。

    返回补插的行数（0＝字典已齐）。调用方：`init_db()` 启动种入 ＋
    `GET /assets/categories` 读到空表时兜底（老库刚建完表、还没重启过的窗口）。
    """
    from app.models.asset import AssetCategory, DEFAULT_ASSET_CATEGORIES

    existing = set((await session.execute(sqlalchemy.select(AssetCategory.name))).scalars().all())
    added = 0
    for item in DEFAULT_ASSET_CATEGORIES:
        name = str(item.get("name") or "").strip()
        if not name or name in existing:
            continue
        session.add(
            AssetCategory(
                name=name,
                sort=int(item.get("sort") or 0),
                note=item.get("note"),
                active=True,
            )
        )
        added += 1
    if added:
        await session.flush()
        logger.info("Seeded %d asset_categories rows", added)
    return added


async def _seed_asset_categories():
    """`init_db()` 用的独立会话包装：失败只告警，不阻断服务启动（照本文件其它兜底口）。"""
    try:
        async with async_session_factory() as session:
            await ensure_default_asset_categories(session)
            await session.commit()
    except Exception as e:
        logger.warning("seed asset_categories 失败（降级）: %s", e)


async def _ensure_autoclip_runs_table():
    """确保 autoclip_runs 表存在（旧库升级时 create_all 不会新建该表，需要显式建）。"""
    from sqlalchemy import inspect as sa_inspect

    try:
        async with engine.begin() as conn:
            exists = await conn.run_sync(
                lambda sync_conn: sa_inspect(sync_conn).has_table("autoclip_runs")
            )
        if exists:
            return
        # 表不存在时手动创建（与 ORM 模型字段一致）
        async with engine.begin() as conn:
            await conn.execute(
                sqlalchemy.text("""
                    CREATE TABLE IF NOT EXISTS autoclip_runs (
                        id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
                        episode_id UUID NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
                        autoclip_project_id VARCHAR(100),
                        celery_task_id VARCHAR(100),
                        status VARCHAR(50) DEFAULT 'pending',
                        progress DOUBLE PRECISION DEFAULT 0,
                        message TEXT,
                        error_message TEXT,
                        config JSON,
                        started_at TIMESTAMP,
                        completed_at TIMESTAMP,
                        created_at TIMESTAMP NOT NULL DEFAULT now()
                    )
                """)
            )
            try:
                await conn.execute(
                    sqlalchemy.text(
                        "CREATE INDEX IF NOT EXISTS ix_autoclip_runs_episode_id ON autoclip_runs(episode_id)"
                    )
                )
            except Exception:
                pass
            logger.info("Created autoclip_runs table")
    except Exception as e:
        logger.warning("Failed to ensure autoclip_runs table: %s", e)


async def _apply_compat_migrations():
    """为已存在的表补充本次迭代新增的列，兼容老库升级。

    - slice_tasks.node_id: 记录实际执行任务的 Worker 节点
    - worker_nodes.enabled: 节点启停标记
    - video_metrics.tags: 视频标签（二期）
    """
    migrations = [
        ("slice_tasks", "node_id", "VARCHAR(100)"),
        ("slice_tasks", "source_bucket", "VARCHAR(50)"),
        ("slice_tasks", "source_file_key", "VARCHAR(500)"),
        ("slice_tasks", "watermark_config", "JSON"),
        ("slice_tasks", "vert2horiz_config", "JSON"),
        ("worker_nodes", "enabled", "BOOLEAN DEFAULT TRUE"),
        ("worker_nodes", "cpu_percent", "INTEGER DEFAULT 50"),
        ("system_config", "description", "VARCHAR(500)"),
        ("platform_profiles", "description", "VARCHAR(500)"),
        ("autoclip_projects", "error_message", "TEXT"),
        # 二期：视频标签系统（JSON 数组）
        ("video_metrics", "tags", "JSON"),
        # 二期：JWT 双 Token（会话表新增 refresh_token_hash / access_token_jti）
        ("user_sessions", "refresh_token_hash", "VARCHAR(255)"),
        ("user_sessions", "access_token_jti", "VARCHAR(64)"),
        # 二期方案：数据隔离
        # - users.data_scope：用户数据可见范围（all=全部素材，own=仅自己创建）
        # - projects.created_by：项目创建人（运营专员默认仅可见自己创建的素材）
        ("users", "data_scope", "VARCHAR(20) DEFAULT 'own'"),
        ("projects", "created_by", "UUID"),
        # 短片制作：去水印任务关联来源提示词记录（提示词 → 去水印 → 发布）
        ("watermark_videos", "prompt_record_id", "UUID"),
        # 短片制作：一键豆包生成
        # - users.doubao_account_type：用户默认豆包账户类型（free=免费 / pro=包月会员）
        # - shortdrama_prompts.doubao_*：豆包生成任务状态 / 登录二维码 / 改写闭环等
        ("users", "doubao_account_type", "VARCHAR(20) DEFAULT 'free'"),
        ("shortdrama_prompts", "doubao_status", "VARCHAR(50)"),
        ("shortdrama_prompts", "doubao_account_type", "VARCHAR(20)"),
        ("shortdrama_prompts", "doubao_qrcode", "TEXT"),
        ("shortdrama_prompts", "doubao_screenshot", "TEXT"),
        ("shortdrama_prompts", "doubao_task_id", "VARCHAR(100)"),
        ("shortdrama_prompts", "doubao_message", "TEXT"),
        ("shortdrama_prompts", "doubao_progress", "INTEGER DEFAULT 0"),
        ("shortdrama_prompts", "doubao_error_message", "TEXT"),
        ("shortdrama_prompts", "doubao_approved_prompt", "TEXT"),
        ("shortdrama_prompts", "doubao_rewrite_history", "JSON"),
        ("shortdrama_prompts", "doubao_confirm_token", "VARCHAR(64)"),
        # 短片制作：Seedance 官方 API 直连出片（与豆包 RPA 并行、独立通道）
        # - seedance_*：官方 API 任务状态 / 方舟 task_id / 进度消息 / 失败原因 / 分辨率
        # - gen_channel：成片来源通道（doubao_rpa / seedance_api），便于追溯
        ("shortdrama_prompts", "seedance_status", "VARCHAR(50)"),
        ("shortdrama_prompts", "seedance_task_id", "VARCHAR(100)"),
        ("shortdrama_prompts", "seedance_message", "TEXT"),
        ("shortdrama_prompts", "seedance_error_message", "TEXT"),
        ("shortdrama_prompts", "seedance_resolution", "VARCHAR(20)"),
        ("shortdrama_prompts", "gen_channel", "VARCHAR(20)"),
        # 短片制作：提示词生成默认时长（用户选择时长后即作为当前登录用户的默认值）
        ("users", "prompt_default_duration", "INTEGER"),
        # 一期：视频号账号矩阵 + 短片分析
        # - publish_tasks：账号矩阵 / 小程序库 / 短片来源关联
        # - video_metrics.platform：平台显式标记（视频号/抖音/快手）
        # - publish_materials.prompt_record_id：发布素材来源提示词记录
        ("publish_tasks", "video_account_id", "UUID"),
        ("publish_tasks", "mini_program_id", "UUID"),
        ("publish_tasks", "prompt_record_id", "UUID"),
        ("publish_tasks", "material_id", "UUID"),
        # 方案A：本机真实浏览器发布执行器（executor=local 不投递 celery，由本机执行器接管）
        ("publish_tasks", "executor", "VARCHAR(16) DEFAULT 'remote'"),
        ("video_metrics", "platform", "VARCHAR(50)"),
        ("publish_materials", "prompt_record_id", "UUID"),
        # 视频号素材导入（wechat_download）：episodes 最小粘合字段 source_url
        ("episodes", "source_url", "VARCHAR(2000)"),
        # 剧目管理 P2（0037_episode_drama）：剧集归属剧目；老库由 compat 补列
        ("episodes", "drama_id", "UUID"),
        # 多视频上传「秒差检测」（0050_episode_av_sync_warning）：音画同步标注列。
        # 注意：40/163 部署走 alembic stamp（不执行 upgrade），老库补列只能靠 compat 列表。
        ("episodes", "av_sync_warning", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("episodes", "av_sync_diff", "FLOAT"),
        # 剧目话题标签（0039_drama_topics）
        ("dramas", "topics", "JSON"),
        # 多视频号素材去重（圆桌定稿）：SliceOutput 变体组 + Publication 变体回写
        ("slice_outputs", "variant_group_id", "UUID"),
        ("publications", "variant_id", "UUID"),
        ("slice_tasks", "variant_count", "INTEGER"),
        # 视频封面（0035_slice_task_cover_image）：成品首帧封面图 MinIO key
        ("slice_tasks", "cover_image_key", "VARCHAR(500)"),
        # 发布页位置配置（0035_publish_profile_location）
        ("publish_profiles", "location", "VARCHAR(200)"),
        # 输出档位（0040_slice_task_output_tier）：original/auto/1080p/720p/480p
        ("slice_tasks", "output_tier", "VARCHAR(20)"),
        # 创建任务时的输出→候选关联快照（0080_slice_task_output_clip_ids）
        ("slice_tasks", "output_clip_ids", "JSON"),
        # Remotion 混剪增强（0046_slice_task_remotion_mix）：整包 JSON config，老库由 compat 补列
        ("slice_tasks", "remotion_mix_config", "JSON"),
        # Remotion 混剪增强渲染结果（0047_slice_task_remotion_result）：产物 file_key + 渲染状态
        ("slice_tasks", "remotion_output_file_key", "VARCHAR(500)"),
        ("slice_tasks", "remotion_status", "VARCHAR(20)"),
        # 切片候选高光形态（0042_clip_candidate_clip_type）：suspense_cut/full_highlight/highlight
        ("clip_candidates", "clip_type", "VARCHAR(50)"),
        # 反推提示词本地视频上传（0052_wechat_dl_prompt_task_upload）：
        # source_type 区分 url/upload，file_name 存上传原始文件名。老库靠 compat 补列。
        ("wechat_dl_prompt_tasks", "source_type", "VARCHAR(20) NOT NULL DEFAULT 'url'"),
        ("wechat_dl_prompt_tasks", "file_name", "VARCHAR(255)"),
        # 看板指标自动导入（0053_board_metrics_import，ISSUE #366）：
        # 163 data-update 的 board_data.json → video_metrics。
        # 部署链路只 stamp head，老库加列的唯一生效路径就是这个清单。
        ("video_metrics", "today_play_count", "INTEGER"),
        ("video_metrics", "avg_play_time", "DOUBLE PRECISION"),
        ("video_metrics", "drama_name", "VARCHAR(200)"),
        ("video_metrics", "source", "VARCHAR(20) NOT NULL DEFAULT 'import'"),
        # 素材库（0055_asset_library）：开发/测试库可能已按早期形状建过 asset_* 表，
        # create_all 不给已存在的表加列，所以 board_* 新列在这里补一遍兜底。
        ("asset_productions", "hook_code", "VARCHAR(10)"),
        ("asset_productions", "dispatch_note", "TEXT"),
        ("asset_productions", "board_total", "INTEGER NOT NULL DEFAULT 1"),
        ("asset_productions", "board_tag", "VARCHAR(60)"),
        ("asset_productions", "board_date", "TIMESTAMP"),
        ("asset_productions", "board_name", "VARCHAR(200)"),
        ("asset_productions", "board_tid", "VARCHAR(60)"),
        ("asset_productions", "board_rgid", "VARCHAR(60)"),
        ("asset_productions", "character_card_key", "VARCHAR(500)"),
        ("asset_productions", "drift_reason", "VARCHAR(500)"),
        # 免费豆包通道（11-26 定稿免审直投同批）：`cost` 记该单实际成本（免费通道＝0）。
        # 163 现网早就有这列（information_schema 实测 asset_productions.cost = double precision），
        # 但仓库里 `models/asset.py` 有列、compat 没有 ⇒ 从干净老库部署会「column does not exist」。
        ("asset_productions", "cost", "DOUBLE PRECISION"),
        ("asset_outputs", "board_out_url", "VARCHAR(500)"),
        # D-5（11-03 拍板解析费计入成本）：开发库早先已建过 asset_items，新列靠这里兜底
        ("asset_items", "cost_parse", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        # 钩子原型分类（11-04 拍板①）：老库已建的 asset_items/asset_summaries 补 category_id。
        # 只补列、不补 FK 约束（ADD COLUMN 加约束在老数据上不安全；软下线不硬删，
        # 所以孤儿值风险由接口侧"只允许挑 active 字典项"挡住）。
        ("asset_items", "category_id", "UUID"),
        ("asset_summaries", "category_id", "UUID"),
        # 图片素材（11-05 批 G，0059_asset_media_kind）：video | image。
        # NOT NULL + DEFAULT 'video' 是安全的：存量行全是视频，补列时数据库自己填默认值，
        # 不需要回填脚本。不建索引（两取值 + 99% 是 video，seq scan 更快，
        # 而且 create_all 不会给已存在的表补索引）。
        ("asset_items", "media_kind", "VARCHAR(10) NOT NULL DEFAULT 'video'"),
        # 多卡保序（11-05 批 G，0060_asset_card_asset_ids）：角色卡从「手填一个 MinIO key」
        # 改成「从素材库挑图」，挑出来的顺序就是板上 picDatas 的顺序，所以存 id 数组。
        # 可空、不回填：存量单继续读 character_card_key（读侧有数组用数组、没数组回退单值）。
        ("asset_productions", "card_asset_ids", "JSON"),
        # 反推顺带下载原片（11-05 批 J，0061）：下载动作自己的状态，不进五阶段
        ("asset_items", "download_status", "VARCHAR(10)"),
        # 过审顺手备豆包提示词预览（11-05 批 J，0061）：预览是「看」的，投产仍重新展开；
        # cost_preview 与投产展开同口径不单记钱，列先立着防将来对账没地方写
        ("asset_summaries", "prompt_preview", "TEXT"),
        ("asset_summaries", "prompt_preview_at", "TIMESTAMP"),
        ("asset_summaries", "cost_preview", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
        # 脚本生产载体标记（11-25 批 X，0079）：极简脚本送审造的「壳」候选行。
        # NOT NULL DEFAULT false 安全：存量行全是真候选/真文案，补列时数据库自己填 false，
        # 存量壳（被脚本引用着的 3 行）由 scripts/backfill_summary_is_shell.py 补标。
        ("asset_summaries", "is_shell", "BOOLEAN NOT NULL DEFAULT false"),
        # 时效直链缓存（11-06 播放直链修复）：resolve 成功后存 play_url + 取链时间，
        # 有效期内 source-preview/resolve 免费回放；过期作数、重取自愈。全部可空不回填。
        ("asset_items", "play_url", "TEXT"),
        ("asset_items", "play_url_at", "TIMESTAMP"),
        # 11-06 双产出：出文案时每条候选同步带的豆包网页版完整提示词（可空不回填，
        # NULL=生成失败/未生成，单独补口 POST /assets/summaries/prompt-web）
        ("asset_summaries", "doubao_prompt", "TEXT"),
        # 批 L（11-06 投放进度可视化）：板子侧状态写回。轮询每轮把板面看到的行状态
        # ＋检查时间钉在生产单行上；可空不回填，NULL=没投过板/没有板侧信息。
        ("asset_productions", "board_last_status", "VARCHAR(60)"),
        ("asset_productions", "board_last_check_at", "TIMESTAMP"),
        # 0064（A′ 按运营隔离）：职能开关默认双开、重提说明可空，均不回填
        ("users", "can_review", "BOOLEAN DEFAULT TRUE"),
        ("users", "can_produce", "BOOLEAN DEFAULT TRUE"),
        ("asset_summaries", "resubmit_note", "TEXT"),
        # 0065（11-09 反推提示词自动补投）：终态失败只补投一次的认领标记。
        # INTEGER + server_default '0'：补列时存量行自动填 0（＝没补投过），不回填脚本。
        # 真正的防双扣靠 UPDATE ... WHERE retry_count = 0 的原子认领，不靠这个默认值。
        ("wechat_dl_prompt_tasks", "retry_count", "INTEGER NOT NULL DEFAULT 0"),
        # 0066（批 N 文案预取钩子编号）：可空不回填，NULL=没预取或已被某张单吃掉。
        # 开单时后端把这里的号顶到缺号槽位并当场清空，判据见 create_productions。
        ("asset_summaries", "hook_code", "VARCHAR(10)"),
        # 0067（批 Q 成片回收后自动拼接）：投板时点名的拼接素材 + 顺序 + 最近一次拼的结果。
        # 全部可空不回填：没勾过拼接素材的老单＝NULL，行为完全不变（不拼）。
        ("asset_productions", "concat_asset_id", "UUID"),
        ("asset_productions", "concat_order", "VARCHAR(20)"),
        ("asset_productions", "concat_last_result", "JSON"),
        # 自动拼接的幂等键（哪支豆包成片已经拼过了）。老产物行留 NULL＝没被自动拼过，
        # 第一次重跑回收会给它们各拼一支——那是"补上该拼的"，不是重复。
        ("asset_outputs", "composed_from_output_id", "UUID"),
        # 0070（试产单标记，2026-11-12）：审核员改提示词投豆包验证预期的单——
        # 成片只进审核台做判定依据，不进成片墙/交付包。存量单回填 false＝非试产。
        ("asset_productions", "is_trial", "BOOLEAN NOT NULL DEFAULT FALSE"),
        # 钩子拼接位置（2026-11-20）：head=片头（默认）/ tail=片尾；可空不回填，
        # NULL＝老任务按 head 处理（引擎默认 head，行为不变）。
        # 2026-11-23 补回仓库：这一行此前只活在 163 主机上的 database.py（手工加、没入库），
        # 而 models/material.py:237 的列声明和 api/slice.py 的读写都在 git 里——
        # 谁从 git 重新部署到老库就会缺这列，和 77cbec0 修 config_fp 是同一类坑。
        ("slice_tasks", "hook_position", "VARCHAR(10)"),
        # 0075（极简模式 S2，2026-11-23）：素材库界面偏好（极简/全量）。新表 asset_scripts
        # 由 create_all 建（163 的迁移容器跑 init_db），这里只管老表补列。
        ("user_preferences", "ui_config", "JSON"),
        # 0076（需求三 S3，2026-11-24）：组合导出矩阵的「这条怎么拼出来的」留痕列。
        # 可空不回填，NULL＝不是矩阵产物（手工两段拼／回收自动拼照旧不写）。
        # 新表 asset_overlay_presets 由 create_all 建（163 迁移容器跑 init_db），这里只管老表补列。
        ("asset_outputs", "compose_meta", "JSON"),
        # 任务内真分片（2026-11-28，docs/1128-工程方案-v2）：分片行指向聚合父行，
        # 父行与历史行 NULL 天然兼容；shard_index/shard_total 非分片行 = NULL。
        # 部分索引在下方单独建（create_all 不给已存在表补索引）。
        ("slice_tasks", "hook_transition_enabled", "BOOLEAN NOT NULL DEFAULT FALSE"),
        ("slice_tasks", "parent_task_id", "UUID"),
        ("slice_tasks", "shard_index", "INTEGER"),
        ("slice_tasks", "shard_total", "INTEGER"),
    ]
    async with engine.begin() as conn:
        for table, column, ddl in migrations:
            try:
                exists = await conn.run_sync(
                    lambda sync_conn, _t=table, _c=column: sqlalchemy.inspect(sync_conn).has_column(_t, _c)
                )
            except Exception:
                exists = False
            if not exists:
                try:
                    await conn.execute(
                        sqlalchemy.text(f'ALTER TABLE "{table}" ADD COLUMN IF NOT EXISTS "{column}" {ddl}')
                    )
                    logger.info("Added column %s.%s", table, column)
                except Exception as e:
                    logger.warning("Failed to add column %s.%s: %s", table, column, e)

        # 真分片（2026-11-28）：父行聚合查询走部分索引；create_all 不给已存在表补索引，这里手工建。
        if conn.dialect.name == "postgresql":
            try:
                await conn.execute(sqlalchemy.text(
                    "CREATE INDEX IF NOT EXISTS ix_slice_tasks_parent "
                    "ON slice_tasks(parent_task_id) WHERE parent_task_id IS NOT NULL"
                ))
            except Exception as e:
                logger.warning("Failed to create ix_slice_tasks_parent: %s", e)

        # 0081：存量库也必须在 init_db 链路把 clip_id FK 改成 SET NULL。
        # 生产只 stamp head、不跑 alembic upgrade；若这里不改，passive_deletes
        # 会把“删候选保留成品”错误地交给旧 NO ACTION 约束。仅 PostgreSQL 执行。
        if conn.dialect.name == "postgresql":
            fk_state = (await conn.execute(sqlalchemy.text("""
                SELECT confdeltype FROM pg_constraint
                WHERE conrelid = 'slice_outputs'::regclass
                  AND conname = 'slice_outputs_clip_id_fkey'
                  AND contype = 'f'
            """))).scalar_one_or_none()
            if fk_state != "n":
                await conn.execute(sqlalchemy.text("""
                    ALTER TABLE slice_outputs
                    DROP CONSTRAINT IF EXISTS slice_outputs_clip_id_fkey
                """))
                await conn.execute(sqlalchemy.text("""
                    ALTER TABLE slice_outputs
                    ADD CONSTRAINT slice_outputs_clip_id_fkey
                    FOREIGN KEY (clip_id) REFERENCES clip_candidates(id)
                    ON DELETE SET NULL
                """))
                logger.info("Updated slice_outputs_clip_id_fkey to ON DELETE SET NULL")


async def close_db():
    """Dispose the database engine."""
    await engine.dispose()

async def _ensure_wechat_download_tables():
    """确保 wechat_download 独立包的表存在（并入形态，幂等）。

    wechat_download 使用独立 Base（wechat_download.base.WechatDownloadBase），
    不在主系统 Base.metadata 中，create_all 不会自动建表；此处显式建表，
    兼容未跑 alembic 迁移的环境。生产建议以 alembic 迁移（0029 / 0051）为准。

    注意：必须显式 import models 才能把表注册进独立 Base 的 metadata，
    否则 create_all 面对空 metadata 静默什么都不建（新表会缺 → 查库 500）。
    部署链路不跑 `alembic upgrade head`，这里是新增表（如 wechat_dl_prompt_tasks）
    的唯一兜底，所以这个 import 不能省。
    """
    import wechat_download.models  # noqa: F401  # 触发独立 Base 表注册
    from wechat_download.base import WechatDownloadBase
    try:
        async with engine.begin() as conn:
            await conn.run_sync(WechatDownloadBase.metadata.create_all)
    except Exception as e:
        logging.getLogger(__name__).warning("Failed to ensure wechat_download tables: %s", e)
