from blastradius.common.serve import run
from blastradius.common.telemetry import setup_tracing
from blastradius.mock_llm.app import SERVICE, MockLlmSettings, create_apps


def main() -> None:
    settings = MockLlmSettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    app, admin, _ = create_apps(settings, provider=provider)
    run(app, settings.port, admin, settings.admin_port)


if __name__ == "__main__":
    main()
