"""Minimal offline composition using V3's real factories, without starting services."""
import os

import pytest


@pytest.fixture(scope="session", autouse=True)
def native_host_composition():
    if os.environ.get("MP_V3_TEST_HOST") != "1":
        yield
        return
    from app.application.configuration import ChainRuntimeConfig, SystemConfigService, configure_system_config
    from app.application.query import DataQueryService, configure_data_query_service, reset_data_query_service
    from app.db.adapters.query import SqlAlchemyDataQueryAdapter
    from app.db.oper.systemconfig import SystemConfigOper
    from app.db.session import SessionFactory
    from app.runtime.config import settings
    from app.runtime.settings import configure_runtime_setting_provider
    from app.runtime.extensions.plugin.manager import configure_plugin_runtime_factory
    from app.startup.initializers.cache import configure_cache_dependencies
    from app.startup.initializers.plugins import build_plugin_runtime_graph
    from app.startup.composition.chain import configure_chain_runtime_context, reset_chain_services
    from app.startup.composition.runtime import compose_runtime_dependencies
    from app.startup.initializers.database import prepare_database

    configure_runtime_setting_provider(lambda name: getattr(settings, name))
    configure_cache_dependencies()
    prepare_database()
    system_config = SystemConfigOper()
    with SessionFactory() as session:
        system_config.load_snapshot(session)
    configure_system_config(SystemConfigService(repository=system_config))
    query_adapter = SqlAlchemyDataQueryAdapter(SessionFactory)
    configure_data_query_service(DataQueryService(
        subscriptions=query_adapter, histories=query_adapter, async_executor=None,
    ))
    configure_plugin_runtime_factory(build_plugin_runtime_graph)
    configure_chain_runtime_context(
        dependencies=compose_runtime_dependencies(),
        system_config=system_config,
        configuration=lambda: ChainRuntimeConfig(media_extensions=(".mkv", ".mp4")),
        # These ports are outside the plugin contracts exercised here.
        classification_service=None,
        system_service=None,
    )
    yield
    reset_data_query_service()
    reset_chain_services()
