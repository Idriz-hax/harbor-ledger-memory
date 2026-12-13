"""Declarative config panel for the HLM memory provider.

Loaded by path from the Hermes web server's plugin host (never imported as a
package); it may import only the pure-data ``plugins.memory.config_schema``
module. ``hermes memory setup`` and the dashboard memory panel render these
fields; the web server writes non-secret values to the provider's flat JSON
config (``<hermes_home>/hlm/config.json``) and the secret to the profile's
env store.
"""

from plugins.memory.config_schema import (  # pyright: ignore[reportMissingImports]
    KIND_NUMBER,
    KIND_SECRET,
    KIND_TEXT,
    STORAGE_FLAT_JSON,
    ProviderConfigSchema,
    ProviderField,
)

CONFIG_SCHEMA = ProviderConfigSchema(
    name="hlm",
    label="Harbor Ledger Memory",
    storage=STORAGE_FLAT_JSON,
    docs_url=(
        "https://github.com/Idriz-hax/harbor-ledger-memory"
        "/tree/main/integrations/hermes#readme"
    ),
    fields=(
        ProviderField(
            key="base_url",
            label="HLM server URL",
            kind=KIND_TEXT,
            default="http://127.0.0.1:8765",
            placeholder="http://127.0.0.1:8765",
            description=(
                "Base URL of your HLM server. Plain HTTP is accepted for "
                "loopback hosts only; remote servers must use HTTPS."
            ),
            inline=True,
        ),
        ProviderField(
            key="review_url",
            label="Review UI URL",
            kind=KIND_TEXT,
            placeholder="http://127.0.0.1:8765",
            description=(
                "Optional. Shown with pending proposals; defaults to the "
                "server URL above."
            ),
            inline=True,
        ),
        ProviderField(
            key="timeout_seconds",
            label="Request timeout (seconds)",
            kind=KIND_NUMBER,
            default="30",
            description="Per-request timeout for HLM API calls.",
        ),
        ProviderField(
            key="prefetch_char_budget",
            label="Prefetch budget (characters)",
            kind=KIND_NUMBER,
            default="4000",
            description="Maximum characters of memory context injected per turn.",
        ),
        ProviderField(
            key="HLM_TOKEN",
            label="HLM token",
            kind=KIND_SECRET,
            env_key="HLM_TOKEN",
            description=(
                "Profile-scoped HLM token. Create one with `hlm token create` "
                "or in the HLM UI; the provider reads it from this profile's "
                "secret store."
            ),
            inline=True,
        ),
    ),
)
