"""Explicit offline ports for synthetic probes. No business reads or writes."""

from dataclasses import dataclass

from ..intelligence.configuration import Settings, parse_settings, read_profile
from ..intelligence.prediction import _DOMAINS, NullPredictor, _probe, predict_shadow
from ..intelligence.registry import ProviderRegistry


@dataclass(frozen=True, slots=True)
class PredictionPorts:
    settings: Settings
    registry: ProviderRegistry

    def __post_init__(self):
        if type(self.settings) is not Settings or type(self.registry) is not ProviderRegistry:
            raise TypeError("Expected typed settings and shared registry")

        # Direct Settings construction does not enforce the profile envelope.
        header = {field: getattr(self.settings, field) for field in ("profile", "schema_version", "config_revision")}
        if not parse_settings(header).valid:
            raise ValueError("INVALID_PROFILE")

    def probe(self, domain):
        return _probe(domain, self.settings.prediction, self.registry, strict=True)

    async def predict(self, domain, request, *, permit):
        # Do not probe first. The registry may instantiate a factory, so
        # execution must establish permission before resolving anything.
        return await predict_shadow(
            domain, request, self.settings.prediction, self.registry, permit=permit, _strict=True
        )


async def inspect_profile(name):
    parsed = parse_settings(read_profile(name))
    if not parsed.valid:
        raise ValueError("INVALID_PROFILE")
    settings = parsed.settings
    ports = PredictionPorts(settings, ProviderRegistry.from_settings(settings))
    null = await NullPredictor().predict(None)
    states = {}
    for domain in _DOMAINS:
        result = ports.probe(domain)
        states[domain] = dict(status=result.status, reason_code=result.reason_code)
    return dict(source="packaged_template", template=name, domains=states, null=null.status)
