import 'dart:async';
import 'dart:ffi';
import 'dart:io';
import 'dart:isolate';
import 'package:ffi/ffi.dart';
import 'package:path/path.dart' as p;
import 'identity.dart';
import 'desktop.dart' show whichIn;

final _getSystemDirectory = DynamicLibrary.open('kernel32.dll')
    .lookupFunction<
      Uint32 Function(Pointer<Utf16>, Uint32),
      int Function(Pointer<Utf16>, int)
    >('GetSystemDirectoryW');
final String windowsSystemDirectory = using((arena) {
  final length = _getSystemDirectory(nullptr, 0);
  if (length == 0) {
    throw const FileSystemException('Cannot locate Windows system directory');
  }
  final buffer = arena<Uint16>(length).cast<Utf16>();
  final written = _getSystemDirectory(buffer, length);
  if (written == 0 || written >= length) {
    throw const FileSystemException('Cannot locate Windows system directory');
  }
  return buffer.toDartString(length: written);
});

final windowsBridge = DynamicLibrary.open(
  windowsLibraryPath('maprisma_windows.dll'),
);

String windowsLibraryPath(String name) {
  final bundled = p.join(appFolder(), name);
  final executable = p.basename(Platform.resolvedExecutable).toLowerCase();
  if (File(bundled).existsSync()) return bundled;

  // flutter_tester cannot resolve package URIs. Only the test engine may
  // use the local Flutter project's build output. Installed apps always use
  // the bundled path, even if a DLL is missing.
  final String runner;
  if (executable == 'flutter_tester.exe') {
    final root = Directory.current.path;
    if (Platform.environment['FLUTTER_TEST'] != 'true' ||
        !File(p.join(root, 'windows', 'core_libraries.cmake')).existsSync()) {
      return bundled;
    }
    runner = p.join(root, 'build', 'windows', 'x64', 'runner');
  } else if (const {
    'dart.exe',
    'dartvm.exe',
    'dartaotruntime.exe',
  }.contains(executable)) {
    final library = Isolate.resolvePackageUriSync(
      Uri.parse('package:maprisma_core/maprisma_core.dart'),
    );
    if (library == null || library.scheme != 'file') return bundled;
    runner = library
        .resolve('../../../flutter_app/build/windows/x64/runner')
        .toFilePath();
  } else {
    return bundled;
  }
  for (final mode in ['Release', 'Debug', 'Profile']) {
    final path = p.join(runner, mode, name);
    if (File(path).existsSync()) return path;
  }
  return bundled;
}

typedef _String = Pointer<Utf16>;
typedef _Start =
    Pointer<Void> Function(
      _String,
      _String,
      _String,
      _String,
      _String,
      Pointer<Uint32>,
    );
final _start = _lookupStart('terminal_start');
final _rpcStart = _lookupStart('rpc_start');
_Start _lookupStart(String name) =>
    windowsBridge.lookupFunction<
      Pointer<Void> Function(
        _String,
        _String,
        _String,
        _String,
        _String,
        Pointer<Uint32>,
      ),
      Pointer<Void> Function(
        _String,
        _String,
        _String,
        _String,
        _String,
        Pointer<Uint32>,
      )
    >(name);
final windowsPoll = windowsBridge
    .lookupFunction<Int32 Function(Pointer<Void>), int Function(Pointer<Void>)>(
      'terminal_poll',
    );
final windowsRead = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Pointer<Uint8>, Uint32),
      int Function(Pointer<Void>, Pointer<Uint8>, int)
    >('terminal_read');
final windowsWrite = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Pointer<Uint8>, Uint32),
      int Function(Pointer<Void>, Pointer<Uint8>, int)
    >('terminal_write');
final windowsTerminalContains = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Uint32, Uint64),
      int Function(Pointer<Void>, int, int)
    >('terminal_contains');
final windowsResize = windowsBridge
    .lookupFunction<
      Void Function(Pointer<Void>, Int16, Int16),
      void Function(Pointer<Void>, int, int)
    >('terminal_resize');
final windowsStop = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'terminal_stop',
    );

String _quote(String arg) {
  final escaped = arg.replaceAllMapped(
    RegExp(r'(\\*)"'),
    (m) => m[1]! + m[1]! + r'\"',
  );
  final tail = escaped.replaceFirstMapped(
    RegExp(r'\\+$'),
    (m) => m[0]! + m[0]!,
  );
  return '"$tail"';
}

(String, String) _windowsCommand(List<String> argv) {
  if (!const {'.cmd', '.bat'}.contains(p.extension(argv.first).toLowerCase())) {
    return (argv.first, argv.map(_quote).join(' '));
  }
  // Batch wrappers receive parsed command text. Refuse quotes, expansion
  // markers and control characters that cannot travel literally through cmd.
  if (argv.any((arg) => RegExp(r'["%!\x00-\x1f]').hasMatch(arg))) {
    throw const FormatException('Unsupported character in batch command');
  }
  final cmd = p.join(windowsSystemDirectory, 'cmd.exe');
  final words = argv.map((arg) => '"$arg"').join(' ');
  return (cmd, '"$cmd" /d /v:off /s /c "$words"');
}

(Pointer<Void>, int) startWindowsTerminal(
  List<String> argv,
  String cwd,
  Map<String, String> env,
  String? stdinFile, {
  bool rpc = false,
  bool merge = false,
}) => using((arena) {
  final keys = env.keys.toList()
    ..sort((a, b) => a.toUpperCase().compareTo(b.toUpperCase()));
  final block = [for (final key in keys) '$key=${env[key]}'].join('\x00');
  final id = arena<Uint32>();
  _String native(String s) => s.toNativeUtf16(allocator: arena);
  final (program, command) = _windowsCommand(argv);
  final handle =
      (merge
      ? _lookupStart('merged_start')
      : rpc
      ? _rpcStart
      : _start)(
        native(program),
        native(command),
        native(cwd),
        native('$block\x00'),
        stdinFile == null ? nullptr : native(stdinFile),
        id,
      );
  if (handle == nullptr) {
    throw const FileSystemException('Cannot start Windows terminal');
  }
  return (handle, id.value);
});

final _external = windowsBridge
    .lookupFunction<
      Int32 Function(_String, _String, _String, _String),
      int Function(_String, _String, _String, _String)
    >('terminal_external');
void openWindowsConsole(
  List<String> argv,
  String cwd,
  Map<String, String> env,
) => using((arena) {
  final keys = env.keys.toList()
    ..sort((a, b) => a.toUpperCase().compareTo(b.toUpperCase()));
  final block = [for (final key in keys) '$key=${env[key]}'].join('\x00');
  _String native(String s) => s.toNativeUtf16(allocator: arena);
  final (program, command) = _windowsCommand(argv);
  if (_external(
        native(program),
        native(command),
        native(cwd),
        native('$block\x00'),
      ) ==
      0) {
    throw const FileSystemException('Cannot open Windows console');
  }
});

/// Bounded, newline-based exchanges with a kill-on-close Windows job.
/// Keep total writes below the 64 KiB pipe even if the child never reads.
final class WindowsRpc {
  WindowsRpc(List<String> argv, String cwd, Map<String, String> env)
    : _handle = startWindowsTerminal(argv, cwd, env, null, rpc: true).$1 {
    _poll = Timer.periodic(const Duration(milliseconds: 5), (timer) {
      final count = windowsRead(_handle, _buffer, _capacity);
      if (count < 0) {
        timer.cancel();
        unawaited(_output.close());
      } else if (count > 0) {
        _output.add(_buffer.asTypedList(count).toList());
      }
    });
  }
  static const _capacity = 65536;
  final Pointer<Void> _handle;
  late final Pointer<Uint8> _buffer = calloc<Uint8>(_capacity);
  late final Timer _poll;
  final _output = StreamController<List<int>>();
  Stream<List<int>> get stdout => _output.stream;
  var _written = 0;
  bool _closed = false;
  void send(List<int> bytes) {
    if (_closed || (_written += bytes.length) > 49152) {
      throw StateError('RPC input unavailable');
    }
    _buffer.asTypedList(bytes.length).setAll(0, bytes);
    if (windowsWrite(_handle, _buffer, bytes.length) != bytes.length) {
      throw StateError('RPC worker closed');
    }
  }

  void close() {
    if (_closed) return;
    _closed = true;
    _poll.cancel();
    unawaited(_output.close());
    calloc.free(_buffer);
    windowsStop(_handle);
  }
}

// One-shot byte transport. The child starts suspended in a kill-on-close job.
// The input fits in the 64 KiB pipe even if the child never consumes it.
Future<(List<int>, bool)> windowsBoundedOutput(
  List<String> argv,
  int limit,
  Duration timeout,
  List<int>? input,
  bool merge,
  Map<String, String> environment,
) async {
  const failed = (<int>[], false);
  if (argv.isEmpty ||
      (input?.length ?? 0) > 49152 ||
      argv.any((arg) => arg.contains('\x00'))) {
    return failed;
  }
  final clock = Stopwatch()..start();
  final env = {
    for (final e in environment.entries) e.key.toUpperCase(): e.value,
  };
  final name = argv.first;
  final exe = name == 'curl' || name == 'curl.exe'
      ? p.join(windowsSystemDirectory, 'curl.exe')
      : p.isAbsolute(name)
      ? name
      : whichIn(name, env['PATH'], absoluteOnly: true);
  if (exe == null || p.extension(exe).toLowerCase() != '.exe') return failed;
  final buffer = calloc<Uint8>(65536);
  try {
    final (job, _) = startWindowsTerminal(
      [exe, ...argv.skip(1)],
      Directory.current.path,
      env,
      null,
      rpc: true,
      merge: merge,
    );
    try {
      if (input != null && input.isNotEmpty) {
        buffer.asTypedList(input.length).setAll(0, input);
        if (windowsWrite(job, buffer, input.length) != input.length) {
          return failed;
        }
      }
      windowsBridge.lookupFunction<
        Void Function(Pointer<Void>),
        void Function(Pointer<Void>)
      >('terminal_eof')(job);
      final output = <int>[];
      while (clock.elapsed < timeout) {
        final count = windowsRead(job, buffer, 65536);
        if (count > 0) {
          if (output.length + count > limit) return failed;
          output.addAll(buffer.asTypedList(count));
          continue;
        }
        if (count < 0) {
          final code = windowsPoll(job);
          if (code >= 0) return (output, code == 0);
        }
        await Future<void>.delayed(const Duration(milliseconds: 4));
      }
      return failed;
    } finally {
      windowsStop(job);
    }
  } on FileSystemException {
    return failed;
  } finally {
    calloc.free(buffer);
  }
}
