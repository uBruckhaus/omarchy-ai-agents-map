import 'dart:ffi';
import 'dart:convert';
import 'dart:io';
import 'windows_scan_files.dart';
import 'package:path/path.dart' as p;
import 'windows_terminal.dart' show windowsBridge;
import 'package:ffi/ffi.dart';

// WTS_PROCESS_INFOW from wtsapi32.h.
final class _Process extends Struct {
  @Uint32()
  external int session;
  @Uint32()
  external int pid;
  external Pointer<Utf16> name;
  external Pointer<Void> sid;
}

final _wts = DynamicLibrary.open('wtsapi32.dll');
final _kernel = DynamicLibrary.open('kernel32.dll');
final _enumerate = _wts
    .lookupFunction<
      Int32 Function(
        IntPtr,
        Uint32,
        Uint32,
        Pointer<Pointer<_Process>>,
        Pointer<Uint32>,
      ),
      int Function(int, int, int, Pointer<Pointer<_Process>>, Pointer<Uint32>)
    >('WTSEnumerateProcessesW');
final _free = _wts
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'WTSFreeMemory',
    );
final _session = _kernel
    .lookupFunction<
      Int32 Function(Uint32, Pointer<Uint32>),
      int Function(int, Pointer<Uint32>)
    >('ProcessIdToSessionId');
final _open = _kernel
    .lookupFunction<
      IntPtr Function(Uint32, Int32, Uint32),
      int Function(int, int, int)
    >('OpenProcess');
final _close = _kernel
    .lookupFunction<Int32 Function(IntPtr), int Function(int)>('CloseHandle');
final _times = _kernel
    .lookupFunction<
      Int32 Function(
        IntPtr,
        Pointer<Uint64>,
        Pointer<Uint64>,
        Pointer<Uint64>,
        Pointer<Uint64>,
      ),
      int Function(
        int,
        Pointer<Uint64>,
        Pointer<Uint64>,
        Pointer<Uint64>,
        Pointer<Uint64>,
      )
    >('GetProcessTimes');

final _openProbes = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<_Process>, Uint32, Uint32),
      Pointer<Void> Function(Pointer<_Process>, int, int)
    >('open_probe_jobs');
final _closeProbes = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'close_probe_jobs',
    );
final _args = windowsBridge
    .lookupFunction<
      Pointer<Pointer<Utf16>> Function(IntPtr, Pointer<Int32>, Pointer<Void>),
      Pointer<Pointer<Utf16>> Function(int, Pointer<Int32>, Pointer<Void>)
    >('process_args');
final _freeArgs = windowsBridge
    .lookupFunction<
      Void Function(Pointer<Pointer<Utf16>>),
      void Function(Pointer<Pointer<Utf16>>)
    >('process_args_free');

// npm declares the command name and its actual entry point in package.json.
String? _npmCommand(String script, Set<String> names) {
  if (!RegExp(r'^[A-Za-z]:[\\/]').hasMatch(script)) return null;
  final parts = p.windows.split(p.windows.normalize(script));
  final index = parts.lastIndexWhere(
    (part) => part.toLowerCase() == 'node_modules',
  );
  if (index < 0 || index + 2 >= parts.length) return null;
  final end = index + (parts[index + 1].startsWith('@') ? 3 : 2);
  if (end >= parts.length) return null;
  final root = p.windows.joinAll(parts.take(end));
  final io = WindowsScanFiles();
  try {
    final raw = io.readChecked(
      p.windows.join(root, 'package.json'),
      (fd, size) => size <= 256 * 1024 ? io.readAt(fd, 0, size) : null,
    );
    if (raw == null) return null;
    final manifest = jsonDecode(utf8.decode(raw));
    if (manifest is! Map) return null;
    final bin = manifest['bin'];
    final bins = bin is String ? {parts[end - 1]: bin} : bin;
    if (bins is! Map) return null;
    for (final entry in bins.entries) {
      final path = entry.value;
      if (names.contains(entry.key) &&
          path is String &&
          p.windows.equals(p.windows.join(root, path), script)) {
        return entry.key as String;
      }
    }
  } on FormatException {
    return null;
  } on FileSystemException {
    return null;
  }
  return null;
}

const _interpreters = {'node', 'python', 'python3', 'bun', 'deno'};
String? _agentName(String image, List<String> argv, Set<String> names) {
  var name = image;
  var args = argv.skip(1);
  if (_interpreters.contains(image)) {
    if (args.isEmpty) return null;
    final script = args.first;
    name = p.windows.basenameWithoutExtension(script).toLowerCase();
    if (!names.contains(name)) {
      name = _npmCommand(script, names) ?? '';
    }
    args = args.skip(1);
  }
  if (!names.contains(name) ||
      args.contains('--chrome-native-host') ||
      args.contains('app-server') ||
      args
          .take(3)
          .any(
            const {
              'serve',
              'server',
              'daemon',
              '--service',
              '--daemon',
            }.contains,
          )) {
    return null;
  }
  return name;
}

typedef WindowsAgent = ({
  String name,
  int pid,
  int cpu,
  int birth,
  double started,
});

List<WindowsAgent> windowsAgents(Set<String> names, int currentPid) => using((
  arena,
) {
  final list = arena<Pointer<_Process>>(),
      count = arena<Uint32>(),
      session = arena<Uint32>();
  final result = <WindowsAgent>[];
  if (_session(currentPid, session) == 0 ||
      _enumerate(0, 0, 1, list, count) == 0) {
    return result;
  }
  final times = arena<Uint64>(4);
  final argc = arena<Int32>();
  final probes = _openProbes(list.value, count.value, session.value);
  try {
    for (var i = 0; i < count.value; i++) {
      final process = (list.value + i).ref;
      if (process.session != session.value || process.name == nullptr) continue;
      final image = process.name.toDartString().toLowerCase();
      final name = image
          .replaceFirst(
            RegExp(r'-(?:x86_64|aarch64)-pc-windows-msvc(?=\.exe$)'),
            '',
          )
          .replaceFirst(RegExp(r'\.exe$'), '');
      if (!names.contains(name) && !_interpreters.contains(name)) continue;
      final handle = _open(0x1000, 0, process.pid);
      if (handle == 0) continue;
      try {
        final words = _args(handle, argc, probes);
        if (words == nullptr) continue;
        String? agent;
        try {
          agent = _agentName(name, [
            for (var j = 0; j < argc.value; j++) words[j].toDartString(),
          ], names);
        } finally {
          _freeArgs(words);
        }
        if (agent == null) continue;
        if (_times(handle, times, times + 1, times + 2, times + 3) != 0) {
          result.add((
            name: agent,
            pid: process.pid,
            cpu: times[2] + times[3],
            birth: times[0],
            started: times[0] / 1e7 - 11644473600,
          ));
        }
      } finally {
        _close(handle);
      }
    }
  } finally {
    _closeProbes(probes);
    _free(list.value.cast());
  }
  return result;
});

final windowsParent = windowsBridge
    .lookupFunction<Uint32 Function(Uint32), int Function(int)>('owned_parent');
