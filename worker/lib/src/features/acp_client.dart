import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math';

import 'package:path/path.dart' as p;

import '../adapter_assets.g.dart' show maprismaAppVersion;
import '../posix_ffi.dart';
import '../protocol.dart';
import '../windows_download_io.dart';
import '../windows_config.dart';
import 'acp_permissions.dart';
import 'project_supervisor.dart';
import 'project_usage.dart';

const acpMaxFrameBytes = 1024 * 1024;
const acpMaxFileReadBytes = 2 * 1024 * 1024;
const _credentialBasenames = {
  'auth.json',
  '.credentials.json',
  'credentials.json',
};

String? _extractUpdateText(Map<String, dynamic> update) {
  final content = update['content'];
  if (content is String) return content;
  if (content is Map &&
      content['type'] == 'text' &&
      content['text'] is String) {
    return content['text'] as String;
  }
  if (content is List) {
    final buf = StringBuffer();
    for (final part in content) {
      if (part is Map && part['type'] == 'text' && part['text'] is String) {
        buf.write(part['text']);
      }
    }
    return buf.isEmpty ? null : buf.toString();
  }
  return null;
}

String? _extractProgress(Map<String, dynamic> update) {
  final kind = '${update['sessionUpdate'] ?? ''}';
  if (kind == 'tool_call' || kind == 'tool_call_update') {
    final title = '${update['title'] ?? ''}'.trim();
    final status = '${update['status'] ?? ''}'.trim();
    if (title.isEmpty && status.isEmpty) return null;
    if (title.isNotEmpty && status.isNotEmpty) return '$title ($status)';
    return title.isNotEmpty ? title : status;
  }
  if (kind == 'plan') {
    final entries = update['entries'];
    if (entries is List && entries.isNotEmpty) {
      final first = entries.first;
      if (first is Map && first['content'] is String) {
        return '${first['content']}';
      }
    }
  }
  return null;
}

List<String> _confinedRelativeSegments(
  String root,
  String requested, {
  required bool write,
}) {
  if (root.isEmpty ||
      requested.isEmpty ||
      root.contains('\x00') ||
      requested.contains('\x00')) {
    throw ServiceError('acp_path_forbidden');
  }
  final canonicalRoot = p.normalize(Directory(root).resolveSymbolicLinksSync());
  final candidate = p.isAbsolute(requested)
      ? p.normalize(requested)
      : p.normalize(p.join(canonicalRoot, requested));
  if (candidate == canonicalRoot || !p.isWithin(canonicalRoot, candidate)) {
    throw ServiceError('acp_path_forbidden');
  }
  final rel = p.relative(candidate, from: canonicalRoot);
  final segments = p.split(rel);
  if (segments.isEmpty ||
      segments.any((s) => s.isEmpty || s == '.' || s == '..')) {
    throw ServiceError('acp_path_forbidden');
  }
  if (_credentialBasenames.contains(segments.last.toLowerCase())) {
    throw ServiceError('acp_path_forbidden');
  }
  if (write && segments.any((seg) => seg.toLowerCase() == '.git')) {
    throw ServiceError('acp_path_forbidden');
  }
  return segments;
}

int _errnoOf(FileSystemException e) => e.osError?.errorCode ?? 0;

T _withPinnedParent<T>(
  Posix posix,
  String root,
  String requested, {
  required bool write,
  required T Function(int parentFd, String leaf) action,
}) {
  final segments = _confinedRelativeSegments(root, requested, write: write);
  final canonicalRoot = p.normalize(Directory(root).resolveSymbolicLinksSync());
  var currentFd = posix.openAt(
    -100,
    canonicalRoot,
    Posix.directory | Posix.noFollow,
  );
  try {
    for (var i = 0; i < segments.length - 1; i++) {
      final seg = segments[i];
      int nextFd;
      try {
        nextFd = posix.openAt(currentFd, seg, Posix.directory | Posix.noFollow);
      } on FileSystemException catch (e) {
        final code = _errnoOf(e);
        if (write && code == 2 /* ENOENT */ ) {
          try {
            posix.mkdirAt(currentFd, seg, 0x1ed);
          } on FileSystemException catch (mkErr) {
            if (_errnoOf(mkErr) != 17 /* EEXIST */ ) {
              throw ServiceError('acp_path_forbidden');
            }
          }
          try {
            nextFd = posix.openAt(
              currentFd,
              seg,
              Posix.directory | Posix.noFollow,
            );
          } on FileSystemException {
            throw ServiceError('acp_path_forbidden');
          }
        } else if (code == 2 /* ENOENT */ ) {
          rethrow;
        } else {
          throw ServiceError('acp_path_forbidden');
        }
      }
      posix.close(currentFd);
      currentFd = nextFd;
    }
    return action(currentFd, segments.last);
  } finally {
    posix.close(currentFd);
  }
}

/// Runs a single assignment over Agent Client Protocol (ACP) newline-delimited
/// JSON-RPC 2.0 stdio inside an [InteractiveProjectProcess].
final class AcpClientSession {
  AcpClientSession({
    required this.process,
    required this.effectiveCwd,
    required this.broker,
    this.protocolVersion = 1,
    this.fallbackModel,
    this.onOutput,
    this.onProgress,
    this.onUsage,
  });

  final InteractiveProjectProcess process;
  final String effectiveCwd;
  final AcpPermissionBroker broker;
  final int protocolVersion;
  final String? fallbackModel;
  final void Function(String chunk)? onOutput;
  final void Function(String progress)? onProgress;
  final void Function(AssignmentUsage usage)? onUsage;

  var _nextId = 1;
  var _cancelling = false;
  var _closed = false;
  var _sessionReady = false;
  var _permBusy = false;
  int? _promptRequestId;
  String? _sessionId;
  final _pending = <int, Completer<Object?>>{};
  final _buffer = <int>[];
  StreamSubscription<String>? _sub;
  final _readError = Completer<void>();

  void _sendRaw(Map<String, dynamic> payload) {
    process.sendInput('${jsonEncode(payload)}\n');
  }

  Future<Object?> _request(
    String method, [
    Map<String, dynamic>? params,
    bool isPrompt = false,
  ]) async {
    final id = _nextId++;
    if (isPrompt) _promptRequestId = id;
    final completer = Completer<Object?>();
    _pending[id] = completer;
    _sendRaw({'jsonrpc': '2.0', 'id': id, 'method': method, 'params': ?params});
    return Future.any([
      completer.future,
      _readError.future.then((_) => completer.future),
    ]);
  }

  void _replyResult(Object id, Object? result) {
    _sendRaw({'jsonrpc': '2.0', 'id': id, 'result': result});
  }

  void _replyError(Object id, int code, String message) {
    _sendRaw({
      'jsonrpc': '2.0',
      'id': id,
      'error': {'code': code, 'message': message},
    });
  }

  void _assertNotHardlinkedNonLinux(String resolved) {
    final type = FileSystemEntity.typeSync(resolved, followLinks: false);
    if (type == FileSystemEntityType.notFound) return;
    if (type != FileSystemEntityType.file) {
      throw ServiceError('acp_path_forbidden');
    }
    if (Platform.isWindows && WindowsDownloadIo().lstatOwn(resolved) == null) {
      throw ServiceError('acp_path_forbidden');
    }
    if (Platform.isMacOS) {
      final res = Process.runSync('/usr/bin/stat', ['-f', '%l', resolved]);
      if (res.exitCode != 0 || int.tryParse('${res.stdout}'.trim()) != 1) {
        throw ServiceError('acp_path_forbidden');
      }
    }
  }

  String _readConfinedTextFile(String requested) {
    if (!Platform.isLinux) {
      final resolved = resolveConfinedPath(
        effectiveCwd,
        requested,
        write: false,
      );
      if (Platform.isWindows) {
        // Keep the checked, single-link file and its parents pinned while reading.
        final io = WindowsDownloadIo();
        final fd = io.openAt(-100, resolved, 0);
        try {
          final size = io.statFull(fd).size;
          if (size > acpMaxFileReadBytes) {
            throw const FileSystemException('File exceeds size limit');
          }
          return utf8.decode(io.readAt(fd, 0, size));
        } finally {
          io.close(fd);
        }
      }
      final file = File(resolved);
      if (!file.existsSync()) {
        throw const FileSystemException('File not found');
      }
      _assertNotHardlinkedNonLinux(resolved);
      if (file.lengthSync() > acpMaxFileReadBytes) {
        throw const FileSystemException('File exceeds size limit');
      }
      return file.readAsStringSync();
    }
    final posix = Posix();
    return _withPinnedParent(
      posix,
      effectiveCwd,
      requested,
      write: false,
      action: (parentFd, leaf) {
        int? fd;
        try {
          try {
            fd = posix.openAt(parentFd, leaf, Posix.noFollow | Posix.nonBlock);
          } on FileSystemException catch (e) {
            final code = _errnoOf(e);
            if (code == 2 /* ENOENT */ ) {
              throw const FileSystemException('File not found');
            }
            throw ServiceError('acp_path_forbidden');
          }
          final st = posix.statFull(fd);
          if ((st.mode & 0xf000) != 0x8000 || st.nlink != 1) {
            throw ServiceError('acp_path_forbidden');
          }
          if (st.size > acpMaxFileReadBytes) {
            throw const FileSystemException('File exceeds size limit');
          }
          final bytes = posix.readAt(fd, 0, acpMaxFileReadBytes + 1);
          if (bytes.length > acpMaxFileReadBytes) {
            throw const FileSystemException('File exceeds size limit');
          }
          return utf8.decode(bytes);
        } finally {
          if (fd != null) posix.close(fd);
        }
      },
    );
  }

  void _writeConfinedTextFile(String requested, String content) {
    final bytes = utf8.encode(content);
    if (bytes.length > acpMaxFileReadBytes) {
      throw const FileSystemException('Content exceeds size limit');
    }
    if (!Platform.isLinux) {
      final resolved = resolveConfinedPath(
        effectiveCwd,
        requested,
        write: true,
      );
      if (Platform.isWindows) {
        withPinnedWindowsDirectory(p.dirname(resolved), () {
          _assertNotHardlinkedNonLinux(resolved);
          createWindowsConfig(resolved, bytes: bytes, replace: true);
        });
        return;
      }
      _assertNotHardlinkedNonLinux(resolved);
      final file = File(resolved);
      file.parent.createSync(recursive: true);
      final tmp = File('${file.path}.tmp-${Random.secure().nextInt(1 << 32)}');
      try {
        tmp.writeAsBytesSync(bytes, flush: true);
        _assertNotHardlinkedNonLinux(resolved);
        tmp.renameSync(resolved);
      } finally {
        if (tmp.existsSync()) {
          try {
            tmp.deleteSync();
          } on FileSystemException {
            // Best-effort cleanup.
          }
        }
      }
      return;
    }
    final posix = Posix();
    _withPinnedParent(
      posix,
      effectiveCwd,
      requested,
      write: true,
      action: (parentFd, leaf) {
        final existing = posix.statAt(parentFd, leaf);
        if (existing != null &&
            ((existing.mode & 0xf000) != 0x8000 || existing.nlink != 1)) {
          throw ServiceError('acp_path_forbidden');
        }
        final rng = Random.secure();
        final tmp =
            '.maprisma-acp-${rng.nextInt(1 << 32)}-${rng.nextInt(1 << 32)}';
        int? tmpFd;
        var created = false;
        var renamed = false;
        try {
          tmpFd = posix.openAt(
            parentFd,
            tmp,
            1 | 0x40 | 0x80 | Posix.noFollow,
            0x1a4,
          );
          created = true;
          posix.write(tmpFd, bytes);
          posix.sync(tmpFd);
          posix.close(tmpFd);
          tmpFd = null;
          final beforeRename = posix.statAt(parentFd, leaf);
          if (beforeRename != null &&
              ((beforeRename.mode & 0xf000) != 0x8000 ||
                  beforeRename.nlink != 1)) {
            throw ServiceError('acp_path_forbidden');
          }
          posix.renameAt(parentFd, tmp, parentFd, leaf);
          renamed = true;
          posix.sync(parentFd);
        } finally {
          if (tmpFd != null) posix.close(tmpFd);
          if (created && !renamed) {
            try {
              posix.unlinkAt(parentFd, tmp);
            } on FileSystemException {
              // Best-effort temp cleanup.
            }
          }
        }
      },
    );
  }

  Future<void> _handleFrame(String line) async {
    if (line.trim().isEmpty) return;
    Object? raw;
    try {
      raw = jsonDecode(line);
    } on FormatException {
      return;
    }
    if (raw is! Map) return;
    final msg = Map<String, dynamic>.from(raw);

    // Response to our outbound request.
    if (msg.containsKey('id') && !msg.containsKey('method')) {
      final id = msg['id'];
      if (id is int) {
        if (id == _promptRequestId) {
          _sessionReady = false;
        }
        final completer = _pending.remove(id);
        if (completer != null && !completer.isCompleted) {
          if (msg['error'] case final Map err) {
            completer.completeError(
              ServiceError(
                'project_agent_failed',
                '${err['message'] ?? err['code'] ?? 'ACP request failed'}',
              ),
            );
          } else {
            completer.complete(msg['result']);
          }
        }
      }
      return;
    }

    final method = msg['method'];
    if (method is! String) return;
    final params = msg['params'] is Map
        ? Map<String, dynamic>.from(msg['params'] as Map)
        : const <String, dynamic>{};

    // Notification
    if (!msg.containsKey('id')) {
      if (method == 'session/update') {
        final update = params['update'] is Map
            ? Map<String, dynamic>.from(params['update'] as Map)
            : params;
        final kind = update['sessionUpdate'];
        if (kind == 'agent_message_chunk') {
          final text = _extractUpdateText(update);
          if (text != null && text.isNotEmpty) onOutput?.call(text);
        } else {
          final progress = _extractProgress(update);
          if (progress != null) onProgress?.call(progress);
        }
        final usage = usageFromEvent(update, fallbackModel: fallbackModel);
        if (usage != null) onUsage?.call(usage);
      }
      return;
    }

    final rawId = msg['id'];
    if (rawId is! int && rawId is! String) {
      _failAll(ServiceError('acp_protocol_error', 'Invalid ACP request id'));
      unawaited(process.stop().catchError((Object _) {}));
      return;
    }
    final Object id = rawId;
    try {
      if (method == 'session/request_permission' ||
          method == 'fs/read_text_file' ||
          method == 'fs/write_text_file') {
        if (!_sessionReady || _cancelling || _closed) {
          _replyError(id, -32600, 'ACP session is not active');
          return;
        }
        final reqSid = params['sessionId'];
        if (reqSid is! String || reqSid != _sessionId) {
          _replyError(id, -32602, 'sessionId mismatch');
          return;
        }
      }
      if (method == 'session/request_permission') {
        if (_permBusy) {
          _replyError(
            id,
            -32000,
            'Another permission request is already active',
          );
          return;
        }
        _permBusy = true;
        try {
          final decision = await broker.evaluate(params);
          _replyResult(id, decision.response);
        } finally {
          _permBusy = false;
        }
        return;
      }
      if (method == 'fs/read_text_file') {
        final path = params['path'];
        if (path is! String) {
          _replyError(id, -32602, 'path must be a string');
          return;
        }
        _replyResult(id, {'content': _readConfinedTextFile(path)});
        return;
      }
      if (method == 'fs/write_text_file') {
        if (!broker.canEditInProject) {
          _replyError(id, -32001, 'Write denied by read-only policy');
          return;
        }
        final path = params['path'];
        final content = params['content'];
        if (path is! String || content is! String) {
          _replyError(id, -32602, 'path and content must be strings');
          return;
        }
        _writeConfinedTextFile(path, content);
        _replyResult(id, const <String, dynamic>{});
        return;
      }
      _replyError(id, -32601, 'Method not supported: $method');
    } on ServiceError catch (e) {
      _replyError(id, -32001, e.reason ?? e.code);
    } on FileSystemException catch (e) {
      _replyError(id, -32001, e.message);
    } on FormatException catch (e) {
      _replyError(id, -32001, e.message);
    } on Object catch (e) {
      _replyError(id, -32000, '$e');
    }
  }

  void _dispatchFrame(String line) {
    unawaited(
      _handleFrame(line).catchError((Object err, StackTrace _) {
        _failAll(err);
        unawaited(process.stop().catchError((Object _) {}));
      }),
    );
  }

  void _failAll(Object error) {
    if (_closed) return;
    _closed = true;
    _sessionReady = false;
    for (final c in _pending.values) {
      if (!c.isCompleted) c.completeError(error);
    }
    _pending.clear();
    if (!_readError.isCompleted) _readError.complete();
  }

  void _onChunk(String chunk) {
    if (_closed) return;
    final bytes = utf8.encode(chunk);
    for (final b in bytes) {
      if (_closed) return;
      if (b == 10) {
        final line = utf8.decode(_buffer, allowMalformed: true);
        _buffer.clear();
        _dispatchFrame(line);
      } else {
        if (_buffer.length >= acpMaxFrameBytes) {
          _buffer.clear();
          _failAll(ServiceError('acp_frame_too_large'));
          unawaited(process.stop().catchError((Object _) {}));
          return;
        }
        _buffer.add(b);
      }
    }
  }

  Future<Object?> _awaitWithBudget(
    Future<Object?> future,
    DateTime? deadline,
    String timeoutMessage, {
    Duration? cap,
  }) async {
    Duration? limit;
    if (deadline != null) {
      final rem = deadline.difference(DateTime.now());
      if (rem <= Duration.zero) {
        await cancel();
        throw TimeoutException(timeoutMessage, Duration.zero);
      }
      limit = cap != null && cap < rem ? cap : rem;
    } else {
      limit = cap;
    }
    if (limit == null) return future;
    return future.timeout(
      limit,
      onTimeout: () async {
        await cancel();
        throw TimeoutException(timeoutMessage, limit);
      },
    );
  }

  /// Runs `initialize` -> `session/new` -> `session/prompt`, waits for the
  /// prompt result and clean exit, and returns `0` on success.
  Future<int> run(
    String prompt, {
    Duration? timeout,
    Duration handshakeTimeout = const Duration(seconds: 30),
    void Function()? onPromptSent,
  }) async {
    if (protocolVersion != 1) {
      await process.stop();
      throw ServiceError(
        'acp_unsupported_protocol',
        'Unsupported ACP protocol version $protocolVersion',
      );
    }
    final deadline = timeout == null ? null : DateTime.now().add(timeout);
    _sub = process.output.listen(
      _onChunk,
      onError: (Object err) => _failAll(err),
      onDone: () {
        if (_buffer.isNotEmpty && !_closed) {
          final tail = utf8.decode(_buffer, allowMalformed: true);
          _buffer.clear();
          _dispatchFrame(tail);
        }
        if (!_cancelling && _pending.isNotEmpty) {
          _failAll(ServiceError('acp_connection_closed'));
        }
      },
    );

    try {
      final initResult = await _awaitWithBudget(
        _request('initialize', {
          'protocolVersion': protocolVersion,
          'clientInfo': {'name': 'maprisma', 'version': maprismaAppVersion},
          'clientCapabilities': {
            'fs': {
              'readTextFile': true,
              'writeTextFile': broker.canEditInProject,
            },
          },
        }),
        deadline,
        'ACP handshake timed out',
        cap: handshakeTimeout,
      );
      if (initResult is! Map ||
          initResult['protocolVersion'] != protocolVersion) {
        process.closeInput();
        await process.stop();
        throw ServiceError(
          'acp_unsupported_protocol',
          'Incompatible ACP protocol version: '
              '${initResult is Map ? initResult['protocolVersion'] : null}',
        );
      }

      final created = await _awaitWithBudget(
        _request('session/new', {
          'cwd': effectiveCwd,
          'mcpServers': const <Object>[],
        }),
        deadline,
        'ACP handshake timed out',
        cap: handshakeTimeout,
      );
      if (created is! Map ||
          created['sessionId'] is! String ||
          (created['sessionId'] as String).isEmpty) {
        throw ServiceError('acp_invalid_session');
      }
      _sessionId = created['sessionId'] as String;
      _sessionReady = true;

      final promptFuture = _request('session/prompt', {
        'sessionId': _sessionId,
        'prompt': [
          {'type': 'text', 'text': prompt},
        ],
      }, true);
      onPromptSent?.call();
      final promptResult = await _awaitWithBudget(
        promptFuture,
        deadline,
        'ACP prompt timed out',
      );
      if (_cancelling) {
        process.closeInput();
        await process.stop();
        return -1;
      }
      if (promptResult is! Map) {
        process.closeInput();
        await process.stop();
        throw ServiceError('project_agent_failed', 'Missing ACP prompt result');
      }
      final usage = usageFromEvent(
        Map<String, dynamic>.from(promptResult),
        fallbackModel: fallbackModel,
      );
      if (usage != null) onUsage?.call(usage);

      final stopReason = promptResult['stopReason'];
      if (stopReason == 'cancelled') {
        process.closeInput();
        await process.stop();
        return -1;
      }
      if (stopReason != 'end_turn') {
        process.closeInput();
        await process.stop();
        throw ServiceError(
          'project_agent_failed',
          'ACP prompt ended early ($stopReason)',
        );
      }
      process.closeInput();
      await process.stop();
      return 0;
    } finally {
      _sessionReady = false;
      await _sub?.cancel();
    }
  }

  /// Sends `session/cancel`, waits briefly, and stops the supervised process.
  Future<void> cancel() async {
    if (_cancelling) return;
    _cancelling = true;
    _sessionReady = false;
    final sid = _sessionId;
    if (sid != null) {
      try {
        _sendRaw({
          'jsonrpc': '2.0',
          'method': 'session/cancel',
          'params': {'sessionId': sid},
        });
      } on Object {
        // Stdin may already be closed.
      }
    }
    _failAll(ServiceError('acp_cancelled'));
    process.closeInput();
    await process.stop();
  }
}
