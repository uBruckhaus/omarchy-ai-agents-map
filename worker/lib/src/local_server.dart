import 'dart:async';
import 'dart:convert';
import 'dart:ffi';
import 'dart:io';
import 'dart:typed_data';

import 'local_helper.dart';
import 'posix_ffi.dart';
import 'windows_terminal.dart' show windowsBridge;

final _windowsOwner = windowsBridge
    .lookupFunction<Int32 Function(Int32, Int32), int Function(int, int)>(
      'maprisma_loopback_owner',
    );

/// loopback.loopback_listeners: owners of the sockets listening on a
/// loopback-reachable address on this TCP port (/proc/net/tcp and tcp6).
List<int> loopbackListeners(int port, {String proc = '/proc/net'}) {
  if (Platform.isWindows && proc == '/proc/net') {
    // The portable filesystem represents this account as zero. A foreign
    // or unverified listener blocks startup and must never authorize I/O.
    return switch (_windowsOwner(port, 0)) {
      0 => const [],
      1 => const [0],
      _ => const [-1],
    };
  }
  final owners = <int>[];
  for (final name in ['tcp', 'tcp6']) {
    final String text;
    try {
      text = File('$proc/$name').readAsStringSync();
    } on FileSystemException {
      continue;
    }
    for (final line in const LineSplitter().convert(text).skip(1)) {
      final f = line.trim().split(RegExp(r'\s+'));
      if (f.length < 8 || f[3] != '0A') continue;
      final at = f[1].indexOf(':');
      if (at < 0 || int.tryParse(f[1].substring(at + 1), radix: 16) != port) {
        continue;
      }
      final address = f[1].substring(0, at);
      final reachable = name == 'tcp'
          ? address == '00000000' || address.endsWith('7F')
          : address == '0' * 32 ||
                address == '${'0' * 24}01000000' ||
                address.startsWith('${'0' * 16}FFFF0000') &&
                    address.endsWith('7F');
      if (reachable) owners.add(int.parse(f[7]));
    }
  }
  return owners;
}

bool ownPort(int port, int uid, {String proc = '/proc/net'}) {
  if (Platform.isWindows && proc == '/proc/net' && uid != 0) return false;
  final owners = loopbackListeners(port, proc: proc);
  return owners.isNotEmpty && owners.every((o) => o == uid);
}

/// local_server: the local helper's one request to a model server on this
/// computer (2.2.8, as AI Agents Map 2.4.0's plugin_ai.local_http). No agent
/// program is started and no proxy is used: a plain socket to 127.0.0.1.
///
/// 1. [loopbackPost] refuses a port whose loopback listeners are not all
///    this account's (provider_ops.ownPort): a first filter only.
/// 2. It connects to `127.0.0.1:<port>` and, before the first byte, finds
///    the server side of exactly this connection in /proc/net/tcp(6)
///    ([acceptingOwners]: ESTABLISHED or SYN_RECV, local 127.0.0.1:port,
///    remote our own address and port). Every owner must be this account's
///    uid; a system service is not enough ([checkOwnPeer]). While the row is
///    missing it looks again, 25 × 20 ms; otherwise the socket is destroyed
///    and nothing is sent.
/// 3. One fixed `POST /v1/chat/completions` (`Host: 127.0.0.1:<port>`,
///    `Connection: close`, `Content-Length`), a reply bounded in size and
///    time, no retry; a cancel ends it at once.

/// The chat path every one of these servers serves (OpenAI-compatible).
const chatPath = '/v1/chat/completions';

/// One reply of a model server, headers included.
const maxServerReply = 1024 * 1024;

/// How long one answer may take, all of it.
const helperTimeout = Duration(seconds: 600);

const _connectTimeout = Duration(milliseconds: 500);

/// Polls for the kernel to list the accepted side (it is listed at once).
const loopbackPeerTries = 25;

/// States of the server side of one loopback connection in /proc/net/tcp(6)
/// that carry the owner of the listener that took it: `01` ESTABLISHED (the
/// kernel copies the listener's owner into the socket it accepts) and `03`
/// SYN_RECV (printed with the listener's owner). Other states never count.
const _acceptedStates = {'01', '03'};

/// Why a request to a model server failed or was refused.
final class LocalServerError implements Exception {
  const LocalServerError(this.message);
  final String message;
  @override
  String toString() => message;
}

String _notYours(int port) =>
    'The program answering at 127.0.0.1:$port does not run under your '
    'account: nothing was sent to it.';

/// Raw bytes of an address of /proc/net/tcp(6) (hex, 32-bit words in host
/// byte order); an IPv4-mapped IPv6 address as its IPv4 bytes. Null when it
/// is not procfs' fixed width.
List<int>? _procAddress(String hex) {
  if (hex.length != 8 && hex.length != 32) return null;
  final raw = <int>[];
  for (var i = 0; i < hex.length; i += 2) {
    final b = int.tryParse(hex.substring(i, i + 2), radix: 16);
    if (b == null) return null;
    raw.add(b);
  }
  final bytes = <int>[];
  for (var i = 0; i < raw.length; i += 4) {
    final word = raw.sublist(i, i + 4);
    bytes.addAll(Endian.host == Endian.little ? word.reversed : word);
  }
  return _unmapped(bytes);
}

List<int> _unmapped(List<int> bytes) =>
    bytes.length == 16 &&
        bytes.take(10).every((b) => b == 0) &&
        bytes[10] == 0xff &&
        bytes[11] == 0xff
    ? bytes.sublist(12)
    : bytes;

bool _same(List<int> a, List<int> b) {
  if (a.length != b.length) return false;
  for (var i = 0; i < a.length; i++) {
    if (a[i] != b[i]) return false;
  }
  return true;
}

/// The owners (uids) of the sockets that accepted the loopback connection
/// from [peer]:[peerPort] (our socket's own address and port) to
/// `127.0.0.1:`[port]: the server side of exactly that connection, so the
/// owner of whichever listener took it. `[]`: not listed (yet); null: it
/// cannot be told (/proc/net/tcp unreadable or not in procfs' format).
List<int>? acceptingOwners(
  int port,
  InternetAddress peer,
  int peerPort, {
  String procNet = '/proc/net',
}) {
  final want = _unmapped(peer.rawAddress.toList());
  final host = InternetAddress.loopbackIPv4.rawAddress;
  final owners = <int>[];
  for (final name in const ['tcp', 'tcp6']) {
    final String text;
    try {
      text = File('$procNet/$name').readAsStringSync();
    } on FileSystemException {
      if (name == 'tcp') return null; // tcp6 is missing without IPv6
      continue;
    }
    for (final line in const LineSplitter().convert(text).skip(1)) {
      final f = line.trim().split(RegExp(r'\s+'));
      if (f.length < 8 || !_acceptedStates.contains(f[3])) continue;
      final local = f[1].lastIndexOf(':'), remote = f[2].lastIndexOf(':');
      if (local < 0 || remote < 0) return null;
      if (int.tryParse(f[1].substring(local + 1), radix: 16) != port ||
          int.tryParse(f[2].substring(remote + 1), radix: 16) != peerPort) {
        continue;
      }
      final localIp = _procAddress(f[1].substring(0, local));
      final remoteIp = _procAddress(f[2].substring(0, remote));
      if (localIp == null || remoteIp == null) return null;
      if (!_same(localIp, host) || !_same(remoteIp, want)) continue;
      final uid = int.tryParse(f[7]);
      if (uid == null || uid < 0) return null;
      owners.add(uid);
    }
  }
  return owners;
}

/// On a [socket] connected to `127.0.0.1:`[port], before any byte is sent:
/// the socket that accepted this very connection ([acceptingOwners]) belongs
/// to [uid], this account; a system service is not enough. Throws
/// [LocalServerError] otherwise, also when it cannot be told. Binds the check
/// to the listener that answers, not to one that listened on the port
/// before.
Future<void> checkOwnPeer(
  Socket socket,
  int port, {
  required int? uid,
  String procNet = '/proc/net',
  int tries = loopbackPeerTries,
  Duration pause = const Duration(milliseconds: 20),
}) async {
  final cannotTell = LocalServerError(
    'Cannot tell who answers at 127.0.0.1:$port: nothing was sent.',
  );
  final InternetAddress ours;
  final int ourPort;
  try {
    if (socket.remotePort != port ||
        !_same(
          socket.remoteAddress.rawAddress,
          InternetAddress.loopbackIPv4.rawAddress,
        )) {
      throw cannotTell;
    }
    ours = socket.address;
    ourPort = socket.port;
  } on SocketException {
    throw cannotTell;
  }
  List<int>? owners = const [];
  for (var i = 0; i < tries; i++) {
    if (Platform.isWindows && procNet == '/proc/net') {
      final result = _windowsOwner(port, ourPort);
      if (result == 1) return;
      if (result < 0) throw cannotTell;
      await Future<void>.delayed(pause);
      continue;
    }
    owners = acceptingOwners(port, ours, ourPort, procNet: procNet);
    if (owners == null || owners.isNotEmpty) break;
    await Future<void>.delayed(pause);
  }
  if (owners == null || owners.isEmpty) throw cannotTell;
  if (owners.any((owner) => owner != uid)) {
    throw LocalServerError(_notYours(port));
  }
}

List<int>? _unchunk(List<int> body) {
  final out = <int>[];
  var pos = 0;
  for (var n = 0; n < 4096; n++) {
    var end = -1;
    for (var i = pos; i + 1 < body.length; i++) {
      if (body[i] == 13 && body[i + 1] == 10) {
        end = i;
        break;
      }
    }
    if (end < 0) return null;
    final line = latin1.decode(body.sublist(pos, end)).split(';').first.trim();
    if (!RegExp(r'^[0-9A-Fa-f]{1,8}$').hasMatch(line)) return null;
    final size = int.parse(line, radix: 16);
    if (size == 0) return out;
    final start = end + 2;
    if (body.length < start + size + 2) return null;
    out.addAll(body.sublist(start, start + size));
    pos = start + size + 2;
  }
  return null;
}

/// (HTTP status, JSON reply or null) of one parsed reply.
(int, Object?) _parseReply(List<int> reply) {
  const bad = LocalServerError('No valid reply from the model server.');
  var split = -1;
  for (var i = 0; i + 3 < reply.length; i++) {
    if (reply[i] == 13 &&
        reply[i + 1] == 10 &&
        reply[i + 2] == 13 &&
        reply[i + 3] == 10) {
      split = i;
      break;
    }
  }
  if (split < 0) throw bad;
  final lines = latin1.decode(reply.sublist(0, split)).split('\r\n');
  final status = lines.first.split(' ');
  if (status.length < 2 ||
      !status[0].startsWith('HTTP/1.') ||
      !RegExp(r'^[0-9]{3}$').hasMatch(status[1])) {
    throw bad;
  }
  final headers = <String, String>{};
  for (final h in lines.skip(1)) {
    final at = h.indexOf(':');
    if (at > 0) {
      headers[h.substring(0, at).trim().toLowerCase()] = h
          .substring(at + 1)
          .trim();
    }
  }
  List<int>? payload = reply.sublist(split + 4);
  final length = headers['content-length'] ?? '';
  if ((headers['transfer-encoding'] ?? '').toLowerCase().contains('chunked')) {
    payload = _unchunk(payload);
    if (payload == null) throw bad;
  } else if (RegExp(r'^[0-9]{1,12}$').hasMatch(length)) {
    final n = int.parse(length);
    if (payload.length > n) payload = payload.sublist(0, n);
  }
  final text = utf8.decode(payload, allowMalformed: true);
  Object? value;
  try {
    value = text.trim().isEmpty ? null : jsonDecode(text);
  } on FormatException {
    value = null;
  }
  return (int.parse(status[1]), value);
}

/// The one request: POST [path] with [body] (JSON) to `127.0.0.1:`[port],
/// only after [checkOwnPeer] on the connected socket (and the listeners
/// filter before connecting). Bounded by [timeout] (all of it) and
/// [maxBytes]; [cancel] ends it. Never retried. Throws [LocalServerError].
/// [uid] and [procNet] are this account's and /proc/net unless a test
/// gives others.
Future<(int, Object?)> loopbackPost(
  int port,
  String path,
  Object body, {
  Duration timeout = helperTimeout,
  Future<void>? cancel,
  int? uid,
  String procNet = '/proc/net',
  int maxBytes = maxServerReply,
}) async {
  if (port < 1 ||
      port > 65535 ||
      !path.startsWith('/') ||
      path.contains(RegExp(r'[\s\x00-\x1f\x7f]'))) {
    throw const LocalServerError('Not a model server address.');
  }
  final windowsOwner = Platform.isWindows && procNet == '/proc/net';
  final mine = windowsOwner ? null : uid ?? Posix().uid;
  final owned = windowsOwner
      ? uid == null && _windowsOwner(port, 0) == 1
      : ownPort(port, mine!, proc: procNet);
  if (!owned) {
    throw LocalServerError(_notYours(port));
  }
  final data = utf8.encode(jsonEncode(body));
  final head = latin1.encode(
    'POST $path HTTP/1.1\r\n'
    'Host: 127.0.0.1:$port\r\n'
    'Accept: application/json\r\n'
    'User-Agent: maprisma\r\n'
    'Connection: close\r\n'
    'Content-Type: application/json\r\n'
    'Content-Length: ${data.length}\r\n'
    '\r\n',
  );
  final clock = Stopwatch()..start();
  final Socket socket;
  try {
    socket = await Socket.connect(
      InternetAddress.loopbackIPv4,
      port,
      timeout: timeout < _connectTimeout ? timeout : _connectTimeout,
    );
  } on SocketException {
    throw LocalServerError(
      'The model server at 127.0.0.1:$port does not answer.',
    );
  }
  // Write errors (the server gone) end the read below; never unhandled.
  unawaited(socket.done.then<void>((_) {}, onError: (_) {}));
  final finished = Completer<void>();
  // A cancel during the owner check fails it before anyone awaits it.
  unawaited(finished.future.then<void>((_) {}, onError: (_) {}));
  void fail(Object error) {
    if (!finished.isCompleted) finished.completeError(error);
    socket.destroy();
  }

  var stopped = false;
  unawaited(
    cancel?.then((_) {
      stopped = true;
      fail(const LocalServerError('Stopped'));
    }),
  );
  Timer? timer;
  StreamSubscription<Uint8List>? reading;
  final reply = BytesBuilder(copy: false);
  try {
    await checkOwnPeer(socket, port, uid: mine, procNet: procNet);
    if (stopped) throw const LocalServerError('Stopped');
    final left = timeout - clock.elapsed;
    if (left <= Duration.zero) {
      throw const LocalServerError('No answer in time.');
    }
    timer = Timer(
      left,
      () => fail(const LocalServerError('No answer in time.')),
    );
    reading = socket.listen(
      (chunk) {
        if (reply.length + chunk.length > maxBytes) {
          fail(const LocalServerError('The answer is too long.'));
          return;
        }
        reply.add(chunk);
      },
      onError: (Object error) => fail(
        LocalServerError('The model server on port $port failed: $error'),
      ),
      onDone: () {
        if (!finished.isCompleted) finished.complete();
      },
      cancelOnError: true,
    );
    socket.add(head);
    socket.add(data);
    await finished.future;
  } finally {
    timer?.cancel();
    await reading?.cancel();
    socket.destroy();
  }
  return _parseReply(reply.takeBytes());
}

typedef HelperUsage = ({int input, int cached, int output, double? cost});

/// The shape of [loopbackPost].
typedef LocalServerPost =
    Future<(int, Object?)> Function(
      int port,
      String path,
      Object body, {
      Duration timeout,
      Future<void>? cancel,
      int? uid,
      String procNet,
    });

/// For tests only: what [askLocalServer] sends with instead of
/// [loopbackPost] (a test's own loopback server). Null in the app.
LocalServerPost? debugLocalServerPost;

/// The temperature of a helper's answer (as AI Agents Map).
const helperTemperature = 0.2;

/// (answer text, token use or null) of one chat request to [c]'s server:
/// POST [chatPath] on `127.0.0.1:<port>` through [loopbackPost] ([post] for
/// a test). Refused before anything is sent unless [validHelper]. Exactly
/// one request, never a second or weaker one. Throws [LocalServerError].
Future<(String, HelperUsage?)> askLocalServer(
  HelperCandidate c,
  String prompt, {
  Duration timeout = helperTimeout,
  Future<void>? cancel,
  int? uid,
  String procNet = '/proc/net',
  LocalServerPost? post,
}) async {
  if (!validHelper(c)) {
    throw const LocalServerError('This helper is not ready');
  }
  final body = {
    'model': c.model,
    'stream': false,
    'temperature': helperTemperature,
    'messages': [
      {'role': 'user', 'content': prompt.replaceAll('\x00', '')},
    ],
  };
  final (code, data) = await (post ?? debugLocalServerPost ?? loopbackPost)(
    c.port,
    chatPath,
    body,
    timeout: timeout,
    cancel: cancel,
    uid: uid,
    procNet: procNet,
  );
  if (code == 503) {
    throw LocalServerError(
      '${c.name} is still loading the model: ask again in a moment.',
    );
  }
  if (code < 200 || code >= 300 || data is! Map) {
    final error = data is Map ? data['error'] : null;
    final message = error is Map ? error['message'] : error;
    final text = '${message ?? 'HTTP $code'}';
    throw LocalServerError(
      '${c.name}: ${text.length > 200 ? text.substring(0, 200) : text}',
    );
  }
  final choices = data['choices'];
  final first = choices is List && choices.isNotEmpty ? choices.first : null;
  final message = first is Map ? first['message'] : null;
  final content = message is Map ? message['content'] : null;
  final answer = content is String
      ? content
            .replaceFirst(RegExp(r'^\s*<think>[\s\S]*?</think>\s*'), '')
            .trim()
      : '';
  if (answer.isEmpty) {
    throw LocalServerError('${c.name} gave an empty answer.');
  }
  HelperUsage? usage;
  final used = data['usage'];
  if (used is Map) {
    int count(Object? v) => v is int && v >= 0 ? v : 0;
    final details = used['prompt_tokens_details'];
    final cached = details is Map ? count(details['cached_tokens']) : 0;
    final input = count(used['prompt_tokens']) - cached;
    usage = (
      input: input < 0 ? 0 : input,
      cached: cached,
      output: count(used['completion_tokens']),
      cost: 0.0,
    );
  }
  return (answer, usage);
}

/// [body] with a cancel that a SIGTERM to this worker completes (the
/// task's Stop, as for an agent's look-up), for the time [body] runs.
Future<T> withSigtermCancel<T>(
  Future<T> Function(Future<void> cancel) body,
) async {
  final stop = Completer<void>();
  final watch = Platform.isWindows
      ? null
      : ProcessSignal.sigterm.watch().listen((_) {
          if (!stop.isCompleted) stop.complete();
        });
  try {
    return await body(stop.future);
  } finally {
    await watch?.cancel();
  }
}
