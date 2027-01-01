# Work insights vLLM backend

Work insights can use a separately managed vLLM server with a locally loaded Gemma 4 model. Existing configurations default to Ollama. The classifier uses vLLM completions with first-token log probabilities and keeps the existing prompts, confidence readout, queue, and label ledger.

Require an explicitly configured loopback URL, a verified same-user listener, and a matching model before sending text. Disallow redirects and keep request logging disabled on the classifier server. Token Meter manages labeling while the operator manages vLLM and its GPU memory.

Stage the Windows installation in the existing D:-backed Ubuntu WSL2 distribution with launch files and model storage under the machine's existing tool and model roots. Keep all machine-specific paths outside tracked source. Verify synthetic local classification, the installed Token Meter runtime, and the live backend selection before switching.
