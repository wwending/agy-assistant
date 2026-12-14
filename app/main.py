from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.agy_runner import AgyRunner
from app.backends import (
    ChatBackend,
    create_chat_backend,
    create_enrichment_backend,
    get_backend_name,
    resolve_ai_backend,
)
from app.briefing_mcp import create_briefing_mcp_router
from app.briefing_service import DailyBriefingService
from app.briefings import BriefingStore
from app.channels import (
    AssistantRouter,
    Channel,
    ChannelRegistry,
    TelegramChannel,
    parse_session_key,
)
from app.channels.qq import (
    QQChannelManager,
    QQOnboardingService,
    QQPairingManager,
    QQRuntimeStore,
)
from app.config import Settings, get_settings
from app.mcp_server import create_mcp_router
from app.plugins import PluginContext, PluginManager
from app.scheduler import ProactiveScheduler
from app.scheduler_mcp import create_scheduler_mcp_router
from app.scraper import ArticleScraper
from app.service import ArticleService
from app.storage import ArticleStorage
from app.telegram_bot import TelegramBot
from app.web import create_web_router
from app.web_auth import WebAuthStore

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"


def create_app(
    settings: Settings | None = None,
    service: ArticleService | None = None,
    agy_runner: ChatBackend | AgyRunner | None = None,
    scheduler: ProactiveScheduler | None = None,
) -> FastAPI:
    """Construct and wire FastAPI (Web UI, Capture API, KB & Scheduler MCP, Telegram Bot, Assistant)."""
    explicit_config = any(x is not None for x in (settings, service, agy_runner, scheduler))
    cfg = settings or (service.settings if service is not None else get_settings())

    if agy_runner is None:
        resolved_backend = resolve_ai_backend(cfg)
        runner: ChatBackend | AgyRunner = create_chat_backend(
            cfg, resolved_backend=resolved_backend
        )
    else:
        runner = agy_runner
        resolved_backend = get_backend_name(runner, default="agy")

    if service is None:
        storage = ArticleStorage(cfg.data_dir)
        scraper = ArticleScraper(cfg.data_dir)
        enricher = create_enrichment_backend(
            cfg,
            semaphore=getattr(runner, "_background_semaphore", runner._global_semaphore),
            resolved_backend=resolved_backend,
        )
        svc = ArticleService(
            settings=cfg,
            storage=storage,
            scraper=scraper,
            enricher=enricher,
        )
    else:
        svc = service
        storage = svc.storage

    briefing_store = BriefingStore(cfg.assistant_db_path, cfg.briefings_dir)
    briefing_service = DailyBriefingService(settings=cfg, store=briefing_store, runner=runner)
    sched = scheduler or ProactiveScheduler(
        settings=cfg, runner=runner, briefing_service=briefing_service
    )
    if sched.briefing_service is None:
        sched.briefing_service = briefing_service
    web_auth = WebAuthStore(cfg)
    qq_store = QQRuntimeStore(cfg)
    qq_pairing = QQPairingManager()
    qq_onboarding = QQOnboardingService()

    if explicit_config:
        storage.init_db()
        web_auth.init_db()
        qq_store.init_db()
        runner.init_db()
        briefing_store.init_db()
        sched.init_db()

    channel_registry = ChannelRegistry()
    plugin_manager = PluginManager()
    plugin_context = PluginContext(
        settings=cfg,
        channel_registry=channel_registry,
        service=svc,
        agy_runner=runner,
        scheduler=sched,
    )
    router = AssistantRouter(
        settings=cfg,
        service=svc,
        agy_runner=runner,
        scheduler=sched,
        web_auth=web_auth,
        briefing_store=briefing_store,
        briefing_service=briefing_service,
        channel_registry=channel_registry,
        plugin_manager=plugin_manager,
        plugin_context=plugin_context,
    )
    plugin_context.router = router
    telegram_bot = TelegramBot(
        settings=cfg,
        service=svc,
        agy_runner=runner,
        scheduler=sched,
        web_auth=web_auth,
        plugin_manager=plugin_manager,
        plugin_context=plugin_context,
        briefing_store=briefing_store,
        briefing_service=briefing_service,
    )
    telegram_channel = TelegramChannel(telegram_bot)
    channel_registry.register(telegram_channel)

    application: FastAPI

    def _on_qq_channel_changed(channel: Channel | None) -> None:
        application.state.qq_channel = channel

    qq_manager = QQChannelManager(
        base_settings=cfg,
        store=qq_store,
        registry=channel_registry,
        router=router,
        pairing=qq_pairing,
        onboarding=qq_onboarding,
        on_channel_changed=_on_qq_channel_changed,
    )

    if (
        sched.notify_session_callback is None
        and sched.notify_callback is None
        and sched.notify_targets_callback is None
    ):

        async def notify_session(session_key: str, text: str) -> None:
            channel, _, _ = parse_session_key(session_key)
            fallback_session_key = (
                cfg.primary_telegram_session_key if channel.strip().lower() != "telegram" else None
            )
            delivered, target_key = await channel_registry.send_proactive(
                session_key, text, fallback_session_key=fallback_session_key
            )
            if not delivered:
                logger.warning("Could not deliver proactive notification to %s", target_key)

        async def notify_targets(session_keys: list[str], text: str) -> None:
            has_telegram = any(
                parse_session_key(key)[0].strip().lower() == "telegram" for key in session_keys
            )
            fallback_session_key = None if has_telegram else cfg.primary_telegram_session_key
            result = await channel_registry.send_proactive_many(
                session_keys, text, fallback_session_key=fallback_session_key
            )
            for failed_key in result.failed:
                if result.fallback_delivered is None or len(session_keys) > 1:
                    logger.warning("Could not deliver proactive notification to %s", failed_key)

        sched.notify_session_callback = notify_session
        sched.notify_targets_callback = notify_targets
    svc.add_on_enriched_callback(telegram_bot.on_enriched)
    svc.add_on_enriched_callback(router.on_enriched)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        storage.init_db()
        web_auth.init_db()
        qq_store.init_db()
        runner.init_db()
        briefing_store.init_db()
        sched.init_db()
        sched.seed_default_jobs()
        svc.start_worker()
        try:
            plugin_manager.discover_directory(cfg.plugins_dir)
            plugin_manager.discover_entry_points()
            await plugin_manager.startup(plugin_context)
            for ch in channel_registry.list_channels():
                if ch is qq_manager.active_channel:
                    continue
                try:
                    await ch.start()
                except Exception:
                    logger.exception("Could not start channel %s", ch.name)
            await qq_manager.start_initial()
            sched.start()
            yield
        finally:
            await router.cancel_background_tasks()
            await qq_manager.stop()
            await channel_registry.stop_all()
            await plugin_manager.shutdown()
            await sched.stop()
            await svc.stop_worker()
            runner_shutdown = getattr(runner, "shutdown", None)
            if callable(runner_shutdown):
                await runner_shutdown()

    application = FastAPI(
        title="AGY Personal Assistant & WeChat Article Knowledge Base",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )

    application.state.settings = cfg
    application.state.storage = storage
    application.state.service = svc
    application.state.agy_runner = runner
    application.state.ai_backend_name = resolved_backend
    application.state.ai_backend_configured = (cfg.ai_backend or "auto").strip().lower()
    application.state.scheduler = sched
    application.state.briefing_store = briefing_store
    application.state.briefing_service = briefing_service
    application.state.telegram_bot = telegram_bot
    application.state.channel_registry = channel_registry
    application.state.plugin_manager = plugin_manager
    application.state.router = router
    application.state.telegram_channel = telegram_channel
    application.state.qq_manager = qq_manager
    application.state.qq_channel = None
    application.state.web_auth = web_auth

    qq_manager.prepare_initial(init_db=explicit_config)

    if STATIC_DIR.is_dir():
        application.mount(
            "/static",
            StaticFiles(directory=str(STATIC_DIR)),
            name="static",
        )

    application.include_router(create_mcp_router(settings=cfg, storage=storage))
    application.include_router(create_scheduler_mcp_router(settings=cfg, scheduler=sched))
    application.include_router(create_briefing_mcp_router(settings=cfg, store=briefing_store))
    application.include_router(
        create_web_router(
            settings=cfg,
            service=svc,
            web_auth=web_auth,
            qq_manager=qq_manager,
            briefing_store=briefing_store,
        )
    )

    return application


app = create_app()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    settings = get_settings()
    uvicorn.run(
        create_app(settings=settings),
        host=settings.host,
        port=settings.port,
    )


if __name__ == "__main__":
    main()
