# Optional model capability foundation

The first MM-01 library slice adds independent `reranker`, `decision`, `llm` and `prediction` capabilities. Existing Embedding configuration, Core behavior, and MCP tool schemas are unchanged. The library is not yet connected to recall or automatic memory writes.

```python
from strata_memory.intelligence import CapabilityConfig, ProviderRegistry

registry = ProviderRegistry()
resolution = registry.resolve("decision", CapabilityConfig())
assert resolution.status == "disabled"
# await resolution.provider.decide(request) returns no items and no model scores.
```

All new capabilities default to disabled. Resolution in that state does not construct clients, read model credentials, contact endpoints or return previously cached enabled instances. Importing the package does not require model runtimes. Null results cannot claim `ready` or contain invented predictions.

Only trusted application code can register factories. Register a separate provider per capability, then resolve it using explicit configuration. External factories require a separate `allow_external=True` decision from trusted policy code, checked before cache lookup. This flag is not a user-query parameter or a replacement for scope/privacy authorization. Registered factories must not recursively resolve this registry.

`ready` means a factory produced an object with the required callable interface. It is **not** a health check, a successful model inference or a quality result. Unknown providers return `unsupported`; missing configuration, denied egress and failed construction return explicit `unavailable` reason codes. Exceptions are not echoed. NullProvider instances cannot be promoted to ready through a factory.

Instances are lazily cached by capability and the complete immutable configuration, including model, revision and endpoint. Configuration changes create a separate instance; rebuild the registry or restart to dispose old instances. No hot-reload lifecycle, in-flight result invalidation, invocation deadline, cost routing, secret resolver, automatic fallback or remote adapter is delivered in this slice.

The intended profiles remain: Lite with no new models; Standard with explicitly configured Reranker; Intelligent with optional JEV shadow; Predictive as a research profile. Executable profile templates and integration with existing Config are next work, not commands currently available.

Mac development can continue with contracts, fixtures and controlled adapters. Real JEV testing waits for the chosen backend and protocol verification; an ordinary LLM via OpenRouter must not be labelled an equivalent JEV model. No model has been downloaded or invoked by this module. LLM/JEPA protocols and Null paths are foundations, not complete MM-09 or real prediction support.
