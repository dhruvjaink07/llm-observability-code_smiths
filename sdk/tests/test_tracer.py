
from unittest.mock import MagicMock, patch

from llm_obs.tracer import configure, _shutdown_provider


def test_configure_registers_atexit_cleanup() -> None:
    from llm_obs import tracer as tracer_mod

    tracer_mod._configured = False
    with (
        patch("llm_obs.tracer.trace.get_tracer_provider", return_value=MagicMock()),
        patch("llm_obs.tracer.trace.set_tracer_provider") as mock_set,
        patch("llm_obs.tracer.atexit.register") as mock_register,
        patch("llm_obs.tracer.OTLPSpanExporter"),
    ):
        configure()
        configure()

        registered_functions = [
            call.args[0] for call in mock_register.call_args_list
        ]

        mock_set.assert_called_once()
        assert sum(
            1 for function in registered_functions
            if function.__name__ == "_shutdown_provider"
        ) == 1


def test_shutdown_provider_flushes_and_shuts_down() -> None:
    provider = MagicMock()

    _shutdown_provider(provider)

    provider.force_flush.assert_called_once()
    provider.shutdown.assert_called_once()
