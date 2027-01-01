# Work Insights Ollama tuning

Add Work Insights controls for a 2,048- or 4,096-token context, an optional GPU layer limit, and an idle timeout in seconds. Existing settings retain the 4,096-token context, automatic GPU placement, and two-minute timeout. Keep the raw completion and first-token probability interface. The compact context trims worked examples and live evidence before sending the prompt.

Support using only the configured existing Ollama instance so Token Meter cannot provision a fallback daemon for that configuration. Keep tuning local to Work Insights requests and ignore it when using vLLM. The approved Windows setup uses the installed E4B checkpoint under a new alias, 2,048 tokens, 20 GPU layers, and a 30-second timeout. Preserve the labeling pause and disable the dedicated vLLM login task.

Verify settings migration and validation, prompt fit, classifier requests, the scoped model alias, GPU placement and idle expiry on the existing daemon, and installed runtime parity.
