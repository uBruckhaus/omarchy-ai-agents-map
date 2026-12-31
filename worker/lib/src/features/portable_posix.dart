import 'dart:io';
import 'dart:math';
import 'dart:typed_data';

import 'package:path/path.dart' as p;

import '../posix_ffi.dart';
import '../windows_config.dart';

final class _Handle {
  _Handle(this.path, {this.isDir = false, this.file});
  final String path;
  final bool isDir;
  final RandomAccessFile? file;
  RandomAccessFile? lockFile;
}

/// Pure `dart:io` [Posix] adapter for non-Linux hosts (Windows/macOS) so
/// [AiProjectCenterPlugin] and [prompt_input] operate without `libc.so.6`.
class PortablePosix implements Posix {
  var _nextFd = 1000;
  final _handles = <int, _Handle>{};
  static final _heldLocks = <String>{};

  @override
  int get uid => 0;

  @override
  bool absent(String path) =>
      FileSystemEntity.typeSync(path, followLinks: false) ==
      FileSystemEntityType.notFound;

  String _resolveAt(int dir, String relOrAbs) {
    if (dir == -100 || p.isAbsolute(relOrAbs)) {
      return p.normalize(relOrAbs);
    }
    final parent = _handles[dir];
    if (parent == null) {
      throw FileSystemException('Bad file descriptor', relOrAbs);
    }
    return p.normalize(p.join(parent.path, relOrAbs));
  }

  int _alloc(_Handle h) {
    final fd = _nextFd++;
    _handles[fd] = h;
    return fd;
  }

  void _rejectLink(String path) {
    if (FileSystemEntity.typeSync(path, followLinks: false) ==
        FileSystemEntityType.link) {
      throw FileSystemException('Symlink not allowed', path);
    }
  }

  void _chmodNative(String path, int mode) {
    if (Platform.isWindows) return;
    final res = Process.runSync('/bin/chmod', [
      mode.toRadixString(8),
      path,
    ], runInShell: false);
    if (res.exitCode != 0) {
      throw FileSystemException('chmod failed', path);
    }
  }

  int _nativeMode(String path, int windowsFallback) {
    if (Platform.isWindows) return windowsFallback;
    return FileStat.statSync(path).mode & 0xfff;
  }

  @override
  int privateDirectory(String absolute) {
    final norm = p.normalize(p.absolute(absolute));
    if (Platform.isWindows) {
      protectWindowsStore(norm);
    } else {
      _rejectLink(norm);
      Directory(norm).createSync(recursive: true);
      _rejectLink(norm);
      _chmodNative(norm, 0x1c0);
    }
    return _alloc(_Handle(norm, isDir: true));
  }

  @override
  int existingDirectory(String absolute) {
    final norm = p.normalize(p.absolute(absolute));
    _rejectLink(norm);
    if (!Directory(norm).existsSync()) {
      throw FileSystemException('Directory not found', norm);
    }
    return _alloc(_Handle(norm, isDir: true));
  }

  /// Subclasses can set ownership before the new file becomes visible.
  void createReadWriteFile(File file) {
    file.createSync(recursive: true);
  }

  @override
  int openAt(int dir, String path, int flags, [int mode = 0]) {
    final target = path.isEmpty && dir != -100
        ? (_handles[dir]?.path ?? '')
        : _resolveAt(dir, path);
    final noFollow = (flags & Posix.noFollow) != 0;
    final wantDir = (flags & Posix.directory) != 0;
    final create = (flags & 0x40) != 0;
    final excl = (flags & 0x80) != 0;
    final writeOnly = (flags & 0x03) == 1;
    final readWrite = (flags & 0x03) == 2;
    if (noFollow) _rejectLink(target);
    final entityType = FileSystemEntity.typeSync(
      target,
      followLinks: !noFollow,
    );
    if (wantDir || entityType == FileSystemEntityType.directory) {
      if (entityType != FileSystemEntityType.directory) {
        throw FileSystemException('Not a directory', target);
      }
      return _alloc(_Handle(target, isDir: true));
    }
    if (excl && entityType != FileSystemEntityType.notFound) {
      throw FileSystemException('File exists', target);
    }
    if (!create && entityType == FileSystemEntityType.notFound) {
      throw FileSystemException('File not found', target, const OSError('', 2));
    }
    final f = File(target);
    RandomAccessFile raf;
    if (create && writeOnly) {
      if (excl) {
        f.createSync(recursive: true, exclusive: true);
      } else if (!f.existsSync()) {
        f.createSync(recursive: true);
      }
      if (mode != 0) _chmodNative(target, mode);
      raf = f.openSync(mode: FileMode.writeOnly);
    } else if (readWrite || create) {
      if (!f.existsSync()) {
        createReadWriteFile(f);
        if (mode != 0) _chmodNative(target, mode);
      }
      raf = f.openSync(mode: FileMode.append);
      raf.setPositionSync(0);
    } else {
      raf = f.openSync(mode: FileMode.read);
    }
    return _alloc(_Handle(target, file: raf));
  }

  @override
  List<String> listDir(int dirFd) {
    final h = _handles[dirFd];
    if (h == null || !h.isDir) {
      throw FileSystemException('Not a directory descriptor');
    }
    return Directory(
      h.path,
    ).listSync(followLinks: false).map((e) => p.basename(e.path)).toList();
  }

  static String _lockPath(_Handle h) =>
      p.normalize(h.isDir ? p.join(h.path, '.dir.lock') : h.path);

  @override
  void close(int fd) {
    final h = _handles.remove(fd);
    if (h == null) return;
    try {
      h.file?.closeSync();
    } on FileSystemException {
      // ignore close error
    }
    if (h.lockFile != null) {
      final lockPath = _lockPath(h);
      _heldLocks.remove(lockPath);
      try {
        h.lockFile!.unlockSync();
      } on FileSystemException {
        // ignore unlock error
      }
      try {
        h.lockFile!.closeSync();
      } on FileSystemException {
        // ignore close error
      }
    }
  }

  @override
  void chmod(int fd, int mode) {
    final h = _handles[fd];
    if (h == null) throw FileSystemException('Bad file descriptor');
    _chmodNative(h.path, mode);
  }

  @override
  void chmodPath(String path, int mode) => _chmodNative(path, mode);

  @override
  void sync(int fd) {
    _handles[fd]?.file?.flushSync();
  }

  @override
  void lockExclusive(int fd) {
    final file = _handles[fd]?.file;
    if (file == null) throw const FileSystemException('Invalid lock file');
    file.lockSync(FileLock.blockingExclusive);
  }

  @override
  bool tryLockExclusive(int fd) {
    final file = _handles[fd]?.file;
    if (file == null) throw const FileSystemException('Invalid lock file');
    try {
      file.lockSync(FileLock.exclusive);
      return true;
    } on FileSystemException catch (error) {
      if (Platform.isWindows && error.osError?.errorCode == 33) return false;
      rethrow;
    }
  }

  @override
  void closeLockedDirectory(int fd) => close(fd);

  @override
  bool tryFlock(int fd, {required bool shared}) {
    final h = _handles[fd];
    if (h == null) return false;
    final lockPath = _lockPath(h);
    if (!shared && _heldLocks.contains(lockPath)) return false;
    final type = FileSystemEntity.typeSync(lockPath, followLinks: false);
    if (type == FileSystemEntityType.link ||
        type == FileSystemEntityType.directory) {
      return false;
    }
    RandomAccessFile? lf;
    try {
      lf = File(lockPath).openSync(mode: FileMode.append);
      lf.lockSync(shared ? FileLock.shared : FileLock.exclusive);
      h.lockFile = lf;
      if (!shared) _heldLocks.add(lockPath);
      return true;
    } on FileSystemException {
      if (lf != null) {
        try {
          lf.closeSync();
        } on FileSystemException {
          // ignore close error
        }
      }
      return false;
    }
  }

  @override
  ({int mode, int uid, int size, int nlink, List<int> identity})? lstatOwn(
    String path,
  ) {
    final type = FileSystemEntity.typeSync(path, followLinks: false);
    if (type == FileSystemEntityType.notFound ||
        type == FileSystemEntityType.link) {
      return null;
    }
    final isDir = type == FileSystemEntityType.directory;
    final size = isDir ? 0 : File(path).lengthSync();
    final mod = isDir
        ? Directory(path).statSync().modified.microsecondsSinceEpoch
        : File(path).statSync().modified.microsecondsSinceEpoch;
    return (
      mode:
          (isDir ? 0x4000 : 0x8000) | _nativeMode(path, isDir ? 0x1c0 : 0x180),
      uid: 0,
      size: size,
      nlink: 1,
      identity: [p.normalize(path).hashCode, mod],
    );
  }

  @override
  ({int mode, int uid, int size, int nlink, List<int> identity}) statFull(
    int fd,
  ) {
    final h = _handles[fd];
    if (h == null) throw FileSystemException('Bad file descriptor');
    final info = lstatOwn(h.path);
    if (info == null) throw FileSystemException('Stat failed', h.path);
    return info;
  }

  @override
  ({int mode, int uid, int size}) stat(int fd) {
    final full = statFull(fd);
    return (mode: full.mode, uid: full.uid, size: full.size);
  }

  @override
  ({
    int dev,
    int ino,
    int mode,
    int uid,
    int size,
    int nlink,
    int atimeNs,
    int mtimeNs,
  })?
  statAt(int dir, String name) {
    final target = name.isEmpty && dir != -100
        ? (_handles[dir]?.path ?? '')
        : _resolveAt(dir, name);
    final type = FileSystemEntity.typeSync(target, followLinks: false);
    if (type == FileSystemEntityType.notFound ||
        type == FileSystemEntityType.link) {
      return null;
    }
    final st = FileStat.statSync(target);
    final isDir = type == FileSystemEntityType.directory;
    final mtimeNs = st.modified.microsecondsSinceEpoch * 1000;
    final atimeNs = st.accessed.microsecondsSinceEpoch * 1000;
    return (
      dev: 0,
      ino: target.hashCode,
      mode:
          (isDir ? 0x4000 : 0x8000) |
          _nativeMode(target, isDir ? 0x1c0 : 0x180),
      uid: 0,
      size: isDir ? 0 : st.size,
      nlink: 1,
      atimeNs: atimeNs,
      mtimeNs: mtimeNs,
    );
  }

  @override
  Uint8List readAt(int fd, int offset, int length) {
    final h = _handles[fd];
    if (h?.file == null) throw FileSystemException('Bad file descriptor');
    h!.file!.setPositionSync(offset);
    return h.file!.readSync(length);
  }

  @override
  Uint8List readDescriptor(int fd, int limit) {
    final size = stat(fd).size;
    if (size > limit) {
      throw const FileSystemException('File exceeds size limit');
    }
    return readAt(fd, 0, size);
  }

  @override
  Uint8List readPrefix(int fd, int limit) {
    final h = _handles[fd];
    if (h?.file == null) throw FileSystemException('Bad file descriptor');
    h!.file!.setPositionSync(0);
    return h.file!.readSync(limit);
  }

  @override
  Uint8List readRegular(String path, int limit, {bool follow = false}) {
    if (!follow) _rejectLink(path);
    final f = File(path);
    final len = f.lengthSync();
    if (len > limit) throw FileSystemException('File exceeds size limit', path);
    return f.readAsBytesSync();
  }

  @override
  void write(int fd, List<int> bytes) {
    final h = _handles[fd];
    if (h?.file == null) throw FileSystemException('Bad file descriptor');
    h!.file!.writeFromSync(bytes);
  }

  @override
  void unlinkAt(int dir, String name) {
    final target = _resolveAt(dir, name);
    final type = FileSystemEntity.typeSync(target, followLinks: false);
    if (type == FileSystemEntityType.notFound) {
      throw FileSystemException('Not found', target, const OSError('', 2));
    }
    if (type == FileSystemEntityType.directory) {
      Directory(target).deleteSync();
    } else {
      File(target).deleteSync();
    }
  }

  @override
  void atomicWrite(String path, List<int> bytes) {
    final norm = p.normalize(path);
    _rejectLink(norm);
    final dir = Directory(p.dirname(norm));
    if (!dir.existsSync()) {
      dir.createSync(recursive: true);
      _chmodNative(dir.path, 0x1c0);
    }
    final tmp = File(
      p.join(
        dir.path,
        '.${p.basename(norm)}-${Random.secure().nextInt(1 << 32)}',
      ),
    );
    try {
      tmp.createSync(exclusive: true);
      _chmodNative(tmp.path, 0x180);
      tmp.writeAsBytesSync(bytes, flush: true);
      _rejectLink(norm);
      tmp.renameSync(norm);
    } finally {
      if (tmp.existsSync()) {
        try {
          tmp.deleteSync();
        } on FileSystemException {
          // renamed
        }
      }
    }
  }

  @override
  dynamic noSuchMethod(Invocation invocation) => throw UnsupportedError(
    'PortablePosix does not support ${invocation.memberName}',
  );
}
