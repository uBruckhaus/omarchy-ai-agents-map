import 'dart:convert' show jsonEncode, utf8;

import 'package:crypto/crypto.dart' show sha256;

import 'provider_scans.dart' show addressPort;

/// local_helper: a model server on this computer (llama.cpp, Ollama,
/// LM Studio, or vLLM, Jan, KoboldCpp and Strata when they serve on one of
/// [helperPorts]) that answers the AI help needing no web with one of its
/// models. Since 2.2.8 (as AI Agents Map 2.4.0) Maprisma asks the server
/// itself: no agent program (Pi or any other) is started for it, and the
/// agent helpers of 2.2.7 and before ({agent, provider, model} settings,
/// `local-helper…` consent ids) are void.
///
/// Where a question goes: one `POST /v1/chat/completions` to
/// `127.0.0.1:<port>` (local_server.askLocalServer), the address built from
/// the candidate's port number and never from a URL anyone wrote; nothing is
/// sent unless the socket that accepted this very connection belongs to this
/// account (local_server.checkOwnPeer). One request per question, never
/// retried.
///
/// Nothing promises that a question stays on this PC: the server, or a proxy
/// behind its port, may pass it on (Ollama's cloud models are left out, as a
/// best effort only). Every send names the server, its address and the model,
/// with the warning that it may pass the question on; private data needs the
/// user's consent for that one helper (helperConsentId). Which server and
/// model is the user's choice (Settings › AI help); the app suggests the
/// largest chat model the graphics card holds. The order is a preference
/// only: llama.cpp and LM Studio first; Ollama, vLLM, Jan, KoboldCpp and
/// Strata after them.

/// Model names that are not chat models: speech, embeddings, rerankers,
/// tokenizers, vision parts.
final notChat = RegExp(
  r'tts|whisper|embed|rerank|tokenizer|mmproj|clip|vae|diffusion|flux|sdxl|'
  r'stable-?diffusion|speech|asr|vision-encoder',
  caseSensitive: false,
);

/// Ollama's cloud models (`…-cloud`, `…:cloud`): left out, a best effort
/// only (never the basis of any promise).
final remoteModel = RegExp(r'[:-]cloud$', caseSensitive: false);

/// A model name the app sends as it is: no spaces, quotes or control
/// characters.
final helperModelName = RegExp(r'^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,127}$');

final _runtimeKey = RegExp(r'^[a-z0-9_-]{1,40}$');

const gpuShare = 0.85;

/// The model-server ports the local helper asks on (plugin_ai LOCAL_PORTS:
/// llama-server 8080, Ollama 11434, LM Studio 1234).
const helperPorts = {8080, 11434, 1234};

/// Local LLM servers offered after llama.cpp and LM Studio (see above),
/// with their usual port.
const lastRuntimes = {
  'ollama': 11434,
  'vllm': 8000,
  'jan': 6767,
  'koboldcpp': 5001,
  'strata': 8080,
};
const _firstPorts = {'llamacpp': 8080, 'lmstudio': 1234};

const minBytes = 2 * 1024 * 1024 * 1024;

/// One possible local helper: a detected model server ([runtime] its key,
/// [name] as the map shows it), the [port] on 127.0.0.1 the question is
/// sent to (the only thing the send is built from), one of its chat models,
/// and that model's file size (0: not known).
typedef HelperCandidate = ({
  String runtime,
  String name,
  int port,
  String model,
  int size,
});

/// The usual port of a local LLM server, by its key (llm_engine ports[0]).
int? helperDefaultPort(String runtime) =>
    lastRuntimes[runtime] ?? _firstPorts[runtime];

/// The port a detected model server serves on: from its address, else its
/// usual one.
int? helperServerPort(Map rt) =>
    addressPort('${rt['address'] ?? ''}') ??
    helperDefaultPort('${rt['key'] ?? ''}');

/// A candidate the app may ask: a port of [helperPorts], a runtime key and a
/// plain model name.
bool validHelper(HelperCandidate c) =>
    helperPorts.contains(c.port) &&
    _runtimeKey.hasMatch(c.runtime) &&
    helperModelName.hasMatch(c.model);

/// candidates: every (installed model server on a port of [helperPorts],
/// chat model of it). runtimes: (key, name, installed, address, models);
/// sizeOf: a model's file size. Non-chat models, Ollama's cloud models and
/// names that are not plain are left out. Those on servers in
/// [lastRuntimes] come after llama.cpp and LM Studio.
List<HelperCandidate> helperCandidates(
  List<Map> runtimes,
  int Function(Map runtime, String model) sizeOf,
) {
  final found = <HelperCandidate>[];
  for (final rt in runtimes) {
    if (rt['installed'] != true) continue;
    final key = '${rt['key'] ?? ''}';
    final port = helperServerPort(rt);
    if (port == null || !helperPorts.contains(port)) continue;
    if (!_runtimeKey.hasMatch(key)) continue;
    final name = '${rt['name'] ?? ''}'.isEmpty ? key : '${rt['name']}';
    for (final model in rt['models'] as List? ?? const []) {
      final id = '$model';
      if (notChat.hasMatch(id) ||
          remoteModel.hasMatch(id) ||
          !helperModelName.hasMatch(id)) {
        continue;
      }
      int size;
      try {
        size = sizeOf(rt, id);
      } on Object {
        size = 0;
      }
      found.add((runtime: key, name: name, port: port, model: id, size: size));
    }
  }
  return [...found.where((c) => !helperLast(c)), ...found.where(helperLast)];
}

/// last: a helper on a server offered after llama.cpp and LM Studio (Ollama,
/// vLLM, Jan, KoboldCpp, Strata). A preference only, no promise about where a
/// question goes.
bool helperLast(HelperCandidate c) => lastRuntimes.containsKey(c.runtime);

/// What Settings keeps (ai_local_helper) and the consent is keyed on.
Map<String, dynamic> helperKey(HelperCandidate c) => {
  'runtime': c.runtime,
  'port': c.port,
  'model': c.model,
};

const _keyFields = {'runtime', 'port', 'model'};

/// chosen: the helper confirmed in Settings, while it is still there (its
/// server, port and model). Any other shape, such as the agent helpers'
/// `{agent, provider, model}` before 2.2.8, reads as Off.
HelperCandidate? chosenHelper(List<HelperCandidate> found, dynamic setting) {
  if (setting is! Map ||
      setting.length != _keyFields.length ||
      !setting.keys.every(_keyFields.contains)) {
    return null;
  }
  return found
      .where(
        (c) =>
            c.runtime == setting['runtime'] &&
            c.port == setting['port'] &&
            c.model == setting['model'],
      )
      .firstOrNull;
}

/// The helper as the core hands it to a worker ({runtime, name, port,
/// model}).
Map<String, dynamic> helperJson(HelperCandidate c) => {
  'runtime': c.runtime,
  'name': c.name,
  'port': c.port,
  'model': c.model,
};

/// helperJson read back in a worker: null unless it has exactly those
/// fields and is one the app may ask ([validHelper]).
HelperCandidate? helperFromJson(Object? value) {
  if (value is! Map ||
      value.length != 4 ||
      value['runtime'] is! String ||
      value['name'] is! String ||
      value['port'] is! int ||
      value['model'] is! String) {
    return null;
  }
  final name = value['name'] as String;
  if (name.isEmpty ||
      name.length > 80 ||
      name.codeUnits.any((c) => c < 32 || c == 127)) {
    return null;
  }
  final c = (
    runtime: value['runtime'] as String,
    name: name,
    port: value['port'] as int,
    model: value['model'] as String,
    size: 0,
  );
  return validHelper(c) ? c : null;
}

/// The consent ids of this form. Earlier forms (`local-helper:…`,
/// `local-helper-v2:…`, keyed on an agent and its provider's endpoint)
/// never match: those approvals are void and asked again.
const localConsentPrefix = 'local-server-v3:';

/// consentId: the helper as the user approves it for private data (the
/// activity log): an agent by its command; the local helper by a digest of
/// its server kind, port and model, so that any other destination asks
/// again.
String helperConsentId(String command, [HelperCandidate? c]) {
  if (c == null) return command;
  final exact = jsonEncode([c.runtime, c.port, c.model]);
  return '$localConsentPrefix${sha256.convert(utf8.encode(exact))}';
}

/// suggest: the largest chat model that fits the card (with room for its
/// context); without sizes or a card the first one.
HelperCandidate? suggestHelper(List<HelperCandidate> found, int vram) {
  if (found.isEmpty) return null;
  final limit = vram != 0 ? vram * gpuShare : 0;
  final sized = [
    for (final c in found)
      if (c.size >= minBytes && (limit == 0 || c.size <= limit)) c,
  ];
  if (sized.isNotEmpty) {
    var best = sized.first;
    for (final c in sized) {
      if (c.size > best.size) best = c;
    }
    return best;
  }
  return found.any((c) => c.size != 0) ? null : found.first;
}

/// label: "llama.cpp at 127.0.0.1:8080 · gemma-4-26B": the server, the
/// address the question is sent to, and the model.
String helperLabel(HelperCandidate c, [String runtimeName = '']) =>
    '${runtimeName.isNotEmpty ? runtimeName : c.name} at '
    '127.0.0.1:${c.port} · ${c.model}';
