# Local checks for AI Agents Map

The Python plugin includes a Linux x86-64 executable in this directory. No separate desktop app,
Dart SDK or first-run download is needed. The executable runs as your user for a single operation
requested from Details. It inherits a limited environment. It can inspect local agent configuration
and contact local model services. It can use substantial CPU, RAM and GPU resources when testing.
Agent scenarios and some private model probes need Bubblewrap and Linux namespaces. Unavailable
checks are refused. History belongs to the plugin and can be reset from the scenario view.

## Review and rebuild

The [entry point](bin/checks.dart) accepts a single JSON request on standard input. It supports
setup diagnostics, scenario history and reset, agent benchmarks, provider measurement, llama.cpp
tuning and Ollama model discovery. The private probe entry point is restricted to its isolated
runtime. This build has no desktop UI, general Maprisma command dispatcher, scheduled jobs or
plugin installer. The plugin checks the path, ownership and pinned SHA-256 before launching it.
It never uses a worker supplied by PATH or the user's Maprisma installation.

The Dart sources in lib are the compilation dependencies from maprisma/maprisma
at 02b26dbe90f29116ec78986ca84fc581b186ce8b, under packages/maprisma_core. The plugin adapts llama_tune.dart to check program ownership and use direct loopback requests without redirects. Strata measurement validates the resolved executable and its directories before launch. In model_hub.dart, benchmark children stay in the process group owned by the plugin. Transitive sources
include shared routines outside the seven operations. Dart removes unreachable code during
ahead-of-time compilation. The pinned package lock records the shared kit revision and package
checksums. See [license](LICENSE) and [dependency notices](THIRD_PARTY_NOTICES.md).

The release was built on Linux x86-64 with Dart 3.14.3, the included lockfile and Bubblewrap.
From this directory, prepare the dependencies once, then run the offline build. Use a standalone
Dart SDK executable in DART_BIN if the dart command is a Flutter wrapper.

```sh
dart pub get --enforce-lockfile
bash build.sh
cmp build/maprisma-core maprisma-core
sha256sum maprisma-core
```

The build pins the compilation path inside a network-isolated mount namespace. Compiler versions
or architectures may affect the bytes. The release executable's SHA-256 is
`d77aa690443d499b0c498df50a171b102e372d8e219a9a4885af5f6975e017cd`.
The plugin checks this value in setup_service.py. The build never replaces the shipped executable.
