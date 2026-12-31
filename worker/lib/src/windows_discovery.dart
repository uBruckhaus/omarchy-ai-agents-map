import 'dart:ffi';
import 'dart:io';
import 'package:ffi/ffi.dart';
import 'package:path/path.dart' as p;
import 'model_capacity.dart';
import 'windows_terminal.dart';

final _volume = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Utf16>, Pointer<Uint32>, Pointer<Utf16>),
      int Function(Pointer<Utf16>, Pointer<Uint32>, Pointer<Utf16>)
    >('model_volume');
final _space = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Utf16>, Pointer<Int64>),
      int Function(Pointer<Utf16>, Pointer<Int64>)
    >('model_space');
final _gpu = windowsBridge
    .lookupFunction<
      Int32 Function(Uint32, Pointer<Utf16>, Pointer<Int64>),
      int Function(int, Pointer<Utf16>, Pointer<Int64>)
    >('model_gpu');
final _stamp = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Utf16>, Int32, Pointer<Int64>),
      int Function(Pointer<Utf16>, int, Pointer<Int64>)
    >('model_stamp');
final _open = windowsBridge
    .lookupFunction<
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int64>),
      Pointer<Void> Function(Pointer<Utf16>, Pointer<Int64>)
    >('model_directory');
final _next = windowsBridge
    .lookupFunction<
      Int32 Function(Pointer<Void>, Pointer<Utf16>),
      int Function(Pointer<Void>, Pointer<Utf16>)
    >('model_next');
final _close = windowsBridge
    .lookupFunction<Void Function(Pointer<Void>), void Function(Pointer<Void>)>(
      'model_close',
    );

Map<String, dynamic> windowsHardware() => using((arena) {
  final memory = <String, int>{};
  windowsRam(memory);
  final cards = <Map<String, dynamic>>[];
  final name = arena<Uint16>(128).cast<Utf16>(), size = arena<Int64>();
  for (var i = 0; i < 16; i++) {
    final id = _gpu(i, name, size);
    if (id < 0) break;
    if (id == 0) continue;
    cards.add({
      'name': name.toDartString(),
      'vendor':
          const {0x1002: 'amd', 0x10de: 'nvidia', 0x8086: 'intel'}[id] ??
          'other',
      'vram': size.value,
    });
  }
  return {
    'ram': memory['ram_total'] ?? 0,
    'cpus': Platform.numberOfProcessors,
    'gpus': cards,
  };
});

List<Map<String, String>> windowsMounts() => using((arena) {
  final mask = DynamicLibrary.open(
    'kernel32.dll',
  ).lookupFunction<Uint32 Function(), int Function()>('GetLogicalDrives')();
  final result = <Map<String, String>>[];
  final serial = arena<Uint32>(), fs = arena<Uint16>(260).cast<Utf16>();
  for (var i = 0; i < 26; i++) {
    if (mask & (1 << i) == 0) continue;
    final path = '${String.fromCharCode(65 + i)}:\\';
    if (_volume(path.toNativeUtf16(allocator: arena), serial, fs) != 0) {
      result.add({
        'path': path,
        'identity': serial.value.toString(),
        'filesystem': fs.toDartString(),
      });
    }
  }
  if (result.isEmpty) {
    throw const FileSystemException('No local volumes available');
  }
  return result;
});

({int blocks, int frsize, int bavail})? windowsSpace(String path) => using((
  arena,
) {
  final sizes = arena<Int64>(2);
  if (_space(p.normalize(path).toNativeUtf16(allocator: arena), sizes) == 0) {
    return null;
  }
  return (blocks: sizes[1], frsize: 1, bavail: sizes[0]);
});

List<int>? windowsStamp(String path, {required bool directory}) =>
    using((arena) {
      if (path.contains('\x00') || p.normalize(path) != path) return null;
      final data = arena<Int64>(4);
      return _stamp(
                path.toNativeUtf16(allocator: arena),
                directory ? 1 : 0,
                data,
              ) ==
              0
          ? null
          : data.asTypedList(4).toList();
    });

/// Consume one entry at a time so even a very large directory respects the
/// caller's entry and time budgets. The iterator owns all ancestor pins.
void windowsEntries(String path, bool Function(String, bool) visit) {
  final arena = Arena();
  try {
    final name = arena<Uint16>(260).cast<Utf16>();
    final handle = _open(path.toNativeUtf16(allocator: arena), arena<Int64>(4));
    if (handle == nullptr) {
      throw FileSystemException('Cannot scan directory', path);
    }
    try {
      while (true) {
        final kind = _next(handle, name);
        if (kind < 0) throw FileSystemException('Directory changed', path);
        if (kind == 0) break;
        if (!visit(kind == 3 ? '' : name.toDartString(), kind == 2)) break;
      }
    } finally {
      _close(handle);
    }
  } finally {
    arena.releaseAll();
  }
}
