from blastradius.common.serve import run
from blastradius.common.telemetry import setup_tracing
from blastradius.gateway.app import SERVICE, GatewaySettings, create_app


def main() -> None:
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    settings = GatewaySettings.from_env()
    provider = setup_tracing(SERVICE, settings.otlp_endpoint)
    RedisInstrumentor().instrument(tracer_provider=provider)
    run(create_app(settings, provider=provider), settings.port)


if __name__ == "__main__":
    main()
