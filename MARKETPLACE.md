# AI Agents Map 3.3.1

[![Explore the map and compare sample answers](preview.png)](docs/images/map.png)

Follow a connection from a coding agent to its model, tools and skills.
Draw a new connection to review what would change. Try a read-only folder
in [Quick start](docs/images/quick-start.png) or inspect the suggested
server in [Discover](docs/images/discover.png).

Open [Live agents](docs/images/live-agents.png) with Ctrl+Shift+L to check usage,
return to a session or [compare local models](docs/images/compare.png).
Review the exact text before sending. [Sample results](docs/images/results.png)
show answers, elapsed time and whether a cost was reported.

## Maintainer notes

- The preview and screenshots show the native GTK plugin with inert sample data.
- The eight interface languages and eight Help PDFs are bundled. They need no translation service.
- In `local_replay.py`, opening the comparison reads loaded models from detected Ollama, LM Studio and llama.cpp servers. The fixed loopback ports are 11434, 1234 and 8080. Send checks the selection again and uses the existing same-user peer checks in `plugin_ai.local_http`. Replies are time and size limited. The privacy notice appears before sending.
- Live agents offers three fixed companion executables. Launch checks ownership and permissions, rejects links and uses an argument list. Only LLM Monitor gets the fixed window flag.
- Standard installation is unchanged. The existing installer, package manager, privilege, service management and bundled executable capabilities are documented in the [README](README.md). No new privileged operation or executable binary.
