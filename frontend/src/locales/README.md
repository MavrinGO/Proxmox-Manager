# Interface localization

Locale JSON files live in this folder. Vite discovers every `*.json` file automatically.

## Add a language

1. Copy `en.json`, for example to `de.json`.
2. Keep the same keys and translate their values.
3. Set `__name`, `__flag`, `__name_ru`, and `__name_en` metadata.
4. Rebuild the `web` service. The language appears in the selector automatically.

Missing translations fall back to Russian.

## Change the default language

Set `VITE_DEFAULT_LANGUAGE=en` in the project `.env`, then rebuild the web container. A saved browser choice (`localStorage` key `pm-language`) takes priority. Clear that key in DevTools -> Application -> Local Storage to test the configured default.
