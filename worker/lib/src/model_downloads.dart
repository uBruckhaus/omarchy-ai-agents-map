import 'desktop.dart' show whichIn;
import 'dart:async';
import 'package:crypto/crypto.dart' hide sha256;
import 'package:crypto/crypto.dart' as hashes show sha256;
import 'dart:convert';
import 'dart:io';
import 'dart:math' as math;
import 'package:path/path.dart' as p;
import 'adapter_assets.g.dart';
import 'installers.dart' show checkTrusted;
import 'model_hub.dart';
import 'posix_ffi.dart';
import 'windows_download_io.dart';
import 'provider_ops.dart';
import 'py_values.dart';

/// install_ctl.DownloadError: the connection broke off; trying again
/// resumes the download (jobs.retryable).
final class DownloadError implements Exception {
  DownloadError(this.message);
  final String message;
  @override
  String toString() => message;
}

/// install_ctl.TargetExists: a file of that name is already where a download
/// was to go; it was left as it is.
final class TargetExists extends StateError {
  TargetExists(super.message);
  @override
  String toString() => message;
}

typedef Progress = void Function(double fraction, String text);

/// llm_engine.layout: "flat", "publisher", "blobs" or "".
String modelLayout(String key) =>
    '${(providerFacts['engines'] as Map)[key]?['layout'] ?? ''}';

/// os.path.realpath without strict: links resolved as far as they lead.
String realpathLoose(String path) {
  var current = p.normalize(p.absolute(path));
  for (var i = 0; i < 40; i++) {
    final type = FileSystemEntity.typeSync(current, followLinks: false);
    if (type == FileSystemEntityType.notFound) break;
    if (type != FileSystemEntityType.link) {
      return type == FileSystemEntityType.directory
          ? Directory(current).resolveSymbolicLinksSync()
          : File(current).resolveSymbolicLinksSync();
    }
    final target = Link(current).targetSync();
    current = p.normalize(
      p.isAbsolute(target) ? target : p.join(p.dirname(current), target),
    );
  }
  // What is missing stays as written below the parent that exists.
  final parent = p.dirname(current);
  if (parent == current) return current;
  return p.join(realpathLoose(parent), p.basename(current));
}

/// os.path.commonpath of absolute paths.
String commonPath(Iterable<String> paths) {
  List<String>? common;
  for (final path in paths) {
    final parts = p.split(p.normalize(path));
    if (common == null) {
      common = parts;
      continue;
    }
    var n = 0;
    while (n < common.length && n < parts.length && common[n] == parts[n]) {
      n++;
    }
    common = common.sublist(0, n);
  }
  return common == null || common.isEmpty ? '/' : p.joinAll(common);
}

final class ModelFiles {
  ModelFiles(Posix io, {ModelHub? hub})
    : posix = Platform.isWindows ? WindowsDownloadIo() : io,
      hub = hub ?? ModelHub();
  final Posix posix;
  final ModelHub hub;
  static const maxDownload = 8 * 1024 * 1024 * 1024;
  static final _split = RegExp(r'^(.*)-(\d{5})-of-(\d{5})\.gguf$');

  bool _isDir(int mode) => mode & 0xf000 == 0x4000;
  bool _isRegular(int mode) => mode & 0xf000 == 0x8000;

  /// models_ctl._private_folder: a real folder of this account nobody else
  /// can write to.
  bool privateFolder(String path) {
    final info = posix.lstatOwn(path);
    return info != null &&
        _isDir(info.mode) &&
        info.uid == posix.uid &&
        info.mode & 0x12 == 0;
  }

  /// install_ctl.own_regular_file: a regular file of this account with one name.
  bool ownRegularFile(String path) {
    final info = posix.lstatOwn(path);
    return info != null &&
        _isRegular(info.mode) &&
        info.uid == posix.uid &&
        info.nlink == 1;
  }

  bool _lexists(String path) =>
      FileSystemEntity.typeSync(path, followLinks: false) !=
      FileSystemEntityType.notFound;

  /// models_ctl.gguf_target: (folder to download into, folder to link from).
  (String, String?) ggufTarget(String key, String modelsDir, String repo) {
    if (modelLayout(key) == 'publisher') {
      final at = repo.indexOf('/');
      return (
        p.join(modelsDir, repo.substring(0, at), repo.substring(at + 1)),
        null,
      );
    }
    List<String> entries;
    try {
      entries = [
        for (final e in Directory(modelsDir).listSync(followLinks: false))
          if (p.basename(e.path).toLowerCase().endsWith('.gguf')) e.path,
      ];
    } on FileSystemException {
      entries = [];
    }
    if (entries.isNotEmpty &&
        entries.every(
          (e) =>
              FileSystemEntity.typeSync(e, followLinks: false) ==
              FileSystemEntityType.link,
        )) {
      final targets = {for (final e in entries) p.dirname(realpathLoose(e))};
      if (targets.length == 1) {
        final target = targets.first;
        return privateFolder(target) ? (target, modelsDir) : (modelsDir, null);
      }
      final common = commonPath(targets);
      final router = realpathLoose(modelsDir);
      if (p.split(common).length > 1 &&
          common != router &&
          !p.isWithin(router, common)) {
        final at = repo.indexOf('/');
        final publisher = repo.substring(0, at), name = repo.substring(at + 1);
        final chain = [
          common,
          p.join(common, publisher),
          p.join(common, publisher, name),
        ];
        if (chain.every(
          (c) => (c != common && !_lexists(c)) || privateFolder(c),
        )) {
          return (p.join(common, publisher, name), modelsDir);
        }
      }
    }
    return (modelsDir, null);
  }

  /// install_ctl.open_staging: created new (exclusive, no-follow) or, to
  /// resume, this account's own regular file with one name.
  int openStaging(String partial) {
    const flags = 0x2 | 0x400 | Posix.noFollow | Posix.cloexec;
    try {
      return _locked(
        posix.openAt(-100, partial, flags | 0x40 | 0x80, 0x1a4),
        partial,
      );
    } on FileSystemException {
      if (!_lexists(partial)) rethrow;
    }
    final int fd;
    try {
      fd = posix.openAt(-100, partial, flags);
    } on FileSystemException catch (error) {
      throw StateError(
        '${p.basename(partial)} is not a file this download can continue: ${error.message}',
      );
    }
    final st = posix.statFull(fd);
    if (!_isRegular(st.mode) || st.uid != posix.uid || st.nlink != 1) {
      posix.close(fd);
      throw StateError(
        "${p.basename(partial)} in ${p.dirname(partial)} is not this account's own download; "
        'remove it and try again',
      );
    }
    return _locked(fd, partial);
  }

  /// One download per .part file: a second one (an interrupted job
  /// continued while the first still runs) is refused.
  int _locked(int fd, String partial) {
    if (!posix.tryLockExclusive(fd)) {
      posix.close(fd);
      throw StateError('${p.basename(partial)} is being downloaded already');
    }
    return fd;
  }

  /// curl's deadlines (install_ctl CONNECT_TIMEOUT, STALL_SECONDS, TRANSFER_TIMEOUT).
  static const connectTimeout = 30;
  static const stallSeconds = 60;
  static const transferSeconds = 6 * 3600;

  /// install_ctl.staging_path: with a checksum the staging name carries it
  /// (`<target>.<first 16 hex digits>.part`), so an unfinished download is
  /// only resumed by a download of the same bytes, never by another file (or
  /// another revision) of the same name.
  static String stagingPath(String target, [String sha256 = '']) {
    if (sha256.isEmpty) return '$target.part';
    final tag = sha256.substring(0, math.min(16, sha256.length)).toLowerCase();
    final name = '${p.basename(target)}.$tag.part';
    if (utf8.encode(name).length <= 255) return p.join(p.dirname(target), name);
    final long = sha256.substring(0, math.min(40, sha256.length)).toLowerCase();
    return p.join(p.dirname(target), '.download-$long.part');
  }

  /// install_ctl.download: curl into the staging file (stagingPath; an open
  /// descriptor: curl never opens a path), resumed at our own file's size,
  /// capped by the announced size, renamed into place while the name still
  /// points at it. [replace] false never replaces a file already at target
  /// (TargetExists instead; the finished download is removed).
  Future<void> download(
    String url,
    String target,
    int size,
    Progress progress, {
    int doneBefore = 0,
    int total = 0,
    String sha256 = '',
    bool replace = true,
  }) async {
    if (Platform.isWindows) {
      ensureTrustedDir(p.dirname(target));
    } else {
      Directory(p.dirname(target)).createSync(recursive: true);
    }
    final partial = stagingPath(target, sha256);
    final limit = size != 0 ? size : maxDownload;
    final fd = openStaging(partial);
    try {
      var have = posix.statFull(fd).size;
      if (have > limit) {
        posix.truncate(fd, 0);
        have = 0;
      }
      // A checked download's staging file that already holds every announced
      // byte (stopped before it was placed) is not asked for again (a range
      // past the end fails); its checksum decides below.
      if (!(size != 0 && sha256.isNotEmpty && have == size)) {
        final process = await Process.start('curl', [
          '-fsSL',
          '--proto',
          '=https',
          '--proto-redir',
          '=https',
          '--max-redirs',
          '5',
          '--max-filesize',
          '$limit',
          // Deadlines in curl itself: reaching the server, a transfer that
          // stalls or only trickles (under 1 KiB/s for a minute), and the whole
          // file (resumable: Install again continues it).
          '--connect-timeout',
          '$connectTimeout',
          '--speed-limit',
          '1024',
          '--speed-time',
          '$stallSeconds',
          '--max-time',
          '$transferSeconds',
          if (have > 0) ...['-C', '$have'],
          '--',
          url,
        ]);
        unawaited(process.stdin.close());
        final errors = <int>[];
        final errorsDone = process.stderr.forEach(
          (c) => errors.length < 400 ? errors.addAll(c) : null,
        );
        Object? failure;
        void report() {
          if (total != 0 || size != 0) {
            progress(
              (doneBefore + have) / math.max(1, total != 0 ? total : size),
              '',
            );
          } else {
            progress(
              have / (have + 200 * 1024 * 1024),
              '${have ~/ (1024 * 1024)} MB',
            );
          }
        }

        final ticker = Timer.periodic(
          const Duration(milliseconds: 400),
          (_) => report(),
        );
        // curl's own --max-time, plus a margin: the program is killed (and
        // reaped below) if it is still there.
        final deadline = Timer(Duration(seconds: transferSeconds + 60), () {
          failure ??= DownloadError(
            'the download took too long; Install again continues it',
          );
          process.kill(ProcessSignal.sigkill);
        });
        try {
          await for (final chunk in process.stdout) {
            if (have + chunk.length > limit) {
              failure = StateError('the download is larger than announced');
              process.kill(ProcessSignal.sigkill);
              break;
            }
            posix.write(fd, chunk);
            have += chunk.length;
          }
        } finally {
          ticker.cancel();
          deadline.cancel();
        }
        // Its output is closed: it ends now, else it is killed and reaped.
        final code = await process.exitCode.timeout(
          const Duration(seconds: 10),
          onTimeout: () {
            process.kill(ProcessSignal.sigkill);
            return process.exitCode;
          },
        );
        await errorsDone.catchError((_) {});
        final failed = failure;
        if (failed != null) throw failed;
        if (code != 0) {
          final text = utf8.decode(
            errors.take(400).toList(),
            allowMalformed: true,
          );
          throw DownloadError('download failed: ${text.trim()}');
        }
      }
      final st = posix.statFull(fd);
      if (size != 0 && st.size != size) {
        throw DownloadError('download incomplete');
      }
      if (sha256.isNotEmpty && digestOfFd(fd, sha256) != sha256) {
        posix.truncate(fd, 0);
        final now = posix.lstatOwn(partial);
        if (now != null && now.identity.join(':') == st.identity.join(':')) {
          if (posix case final WindowsDownloadIo io) {
            io.discard(fd);
          } else {
            File(partial).deleteSync();
          }
        }
        throw StateError(
          "${p.basename(target)} does not match the release's checksum; nothing was installed",
        );
      }
      posix.sync(fd);
      final now = posix.lstatOwn(partial);
      if (now == null || now.identity.join(':') != st.identity.join(':')) {
        throw StateError(
          '${p.basename(partial)} was replaced while downloading; nothing was kept',
        );
      }
      if (replace) {
        if (posix case final WindowsDownloadIo io) {
          io.publish(partial, target, st.identity, replace: true);
        } else {
          File(partial).renameSync(target);
        }
      } else {
        placeNew(partial, target, st.identity);
      }
    } finally {
      posix.close(fd);
    }
  }

  /// install_ctl._place_new: the finished staging file gets target's name
  /// only if no file has that name, atomically: a hard link (fails on an
  /// existing name) and the staging name removed, or, without hard links
  /// (e.g. exFAT), renameat2 with RENAME_NOREPLACE. Where neither works it
  /// stops and any file at target stays as it is.
  void placeNew(String partial, String target, List<int> identity) {
    void dropPartial() {
      final now = posix.lstatOwn(partial);
      if (now != null && now.identity.join(':') == identity.join(':')) {
        try {
          File(partial).deleteSync();
        } on PathNotFoundException {
          // gone already
        }
      }
    }

    TargetExists exists() {
      dropPartial();
      return TargetExists(
        '${p.dirname(target)} already has a file named ${p.basename(target)}; it was left as it is',
      );
    }

    if (posix case final WindowsDownloadIo io) {
      if (io.publish(partial, target, identity, discardOnConflict: true) ==
          17) {
        throw TargetExists('$target already exists; it was left as it is');
      }
      return;
    }
    final linked = posix.linkNoFollow(partial, target);
    if (linked == 0) {
      dropPartial();
      return;
    }
    if (linked == 17) throw exists();
    final renamed = posix.renameNoReplace(partial, target);
    if (renamed == 0) return;
    if (renamed == 17) throw exists();
    throw StateError(
      '${p.dirname(target)} cannot take ${p.basename(target)} without risking a file of that name '
      '(error $renamed); nothing was replaced',
    );
  }

  /// install_ctl._sha256_of_fd: SHA-512 for 128 hex digits, else SHA-256.
  String digestOfFd(int fd, [String expected = '']) {
    final chunks = <List<int>>[];
    final sink = ChunkedConversionSink<Digest>.withCallback(
      (d) => chunks.add(d.single.bytes),
    );
    final input = (expected.length == 128 ? sha512 : hashes.sha256)
        .startChunkedConversion(sink);
    var offset = 0;
    while (true) {
      final block = posix.readAt(fd, offset, 1024 * 1024);
      if (block.isEmpty) break;
      input.add(block);
      offset += block.length;
    }
    input.close();
    return chunks.single.map((b) => b.toRadixString(16).padLeft(2, '0')).join();
  }

  /// install_ctl.sha256_of: the digest of a file (by name).
  String digestOf(String path, [String expected = '']) {
    final fd = posix.openAt(-100, path, Posix.noFollow | Posix.cloexec);
    try {
      return digestOfFd(fd, expected);
    } finally {
      posix.close(fd);
    }
  }

  static final _revisionRe = RegExp(r'^[0-9a-f]{40}$');
  static final _sha256Re = RegExp(r'^[0-9a-f]{64}$');

  /// models_ctl.pinned_parts: the repo's current commit and, at that commit,
  /// each part's (path, size, SHA-256) from Hugging Face's LFS data. No
  /// checksum or no revision: nothing is downloaded.
  Future<(String, List<(String, int, String)>)> pinnedParts(
    String repo,
    Map<String, dynamic> entry,
  ) async {
    if (!ModelHub.repoRe.hasMatch(repo)) {
      throw const FormatException('not a Hugging Face model name');
    }
    final host = Uri.parse(hub.base).host;
    final info = await hub.jsonObject('${hub.base}/api/models/$repo');
    final revision = info['sha'];
    if (revision is! String || !_revisionRe.hasMatch(revision)) {
      throw StateError(
        '$host did not say which revision of $repo to download; nothing was downloaded',
      );
    }
    final found = <String, Map>{};
    for (final item in await hub.jsonList(
      '${hub.base}/api/models/$repo/tree/$revision?recursive=1',
    )) {
      if (item is Map && item['path'] is String && item['type'] == 'file') {
        found[item['path'] as String] = item['lfs'] is Map
            ? item['lfs'] as Map
            : const {};
      }
    }
    final paths = [for (final x in entry['paths'] as List) x as String];
    final names = {for (final path in paths) p.basename(path)};
    if (paths.isEmpty ||
        names.length != paths.length ||
        paths.any(
          (path) =>
              !ModelHub.fileRe.hasMatch(path) ||
              p.split(path).contains('..') ||
              p.basename(path).startsWith('.') ||
              utf8.encode(p.basename(path)).length > 255,
        )) {
      throw const FormatException('not a model file of this repository');
    }
    final parts = <(String, int, String)>[];
    for (final path in paths) {
      final lfs = found[path];
      final name = p.basename(path);
      if (lfs == null) {
        throw StateError('$name is no longer in $repo; nothing was downloaded');
      }
      final digest = lfs['oid'], size = lfs['size'];
      if (digest is! String ||
          !_sha256Re.hasMatch(digest) ||
          size is! int ||
          size <= 0 ||
          size >= 1 << 50) {
        throw StateError(
          '$name: no SHA-256 checksum to check it against; nothing was downloaded',
        );
      }
      parts.add((path, size, digest));
    }
    return (revision, parts);
  }

  /// models_ctl._same_bytes: this account's own regular file with one name,
  /// [size] bytes and this SHA-256 (read through one no-follow descriptor).
  bool sameBytes(String path, int size, String digest) {
    if (!ownRegularFile(path)) return false;
    final int fd;
    try {
      fd = posix.openAt(
        -100,
        path,
        Posix.noFollow | Posix.cloexec | Posix.nonBlock,
      );
    } on FileSystemException {
      return false;
    }
    try {
      final st = posix.statFull(fd);
      if (!_isRegular(st.mode) ||
          st.uid != posix.uid ||
          st.nlink != 1 ||
          st.size != size) {
        return false;
      }
      return digestOfFd(fd, digest) == digest;
    } finally {
      posix.close(fd);
    }
  }

  /// models_ctl._ensure_trusted_dir: create [path] only inside trusted
  /// folders and check again afterwards (no link at the end, no `..`, this
  /// account's and not writable by others). Missing folders are made one at a
  /// time with mode 0755 inside the last existing one, held open: a name put
  /// there meanwhile (a link, someone else's folder) stops it.
  void ensureTrustedDir(String path) {
    if (Platform.isWindows) {
      trustedWindowsDirectory(path, create: true);
      return;
    }
    checkTrusted(path, posix);
    final target = p.normalize(path);
    var existing = target;
    final missing = <String>[];
    while (posix.lstatOwn(existing) == null) {
      final parent = p.dirname(existing);
      if (parent == existing) break;
      missing.insert(0, p.basename(existing));
      existing = parent;
    }
    if (missing.isNotEmpty) {
      var fd = posix.openAt(-100, existing, Posix.directory);
      try {
        for (final name in missing) {
          posix.mkdirAt(fd, name, 0x1ed); // 0755 (with the umask)
          final child = posix.openAt(
            fd,
            name,
            Posix.directory | Posix.noFollow,
          );
          posix.close(fd);
          fd = child;
          final st = posix.statFull(fd);
          if (st.uid != posix.uid || st.mode & 0x12 != 0) {
            throw StateError(
              '${p.join(existing, name)} is not a folder only you can change; nothing was downloaded',
            );
          }
        }
      } finally {
        posix.close(fd);
      }
    }
    checkTrusted(path, posix);
  }

  /// models_ctl._link_into: linkDir/name -> target; an own dangling link
  /// there (its target missing) is replaced atomically, anything else is
  /// left as it is.
  void linkInto(String linkDir, String name, String target) {
    final link = p.join(linkDir, name);
    if (posix case final WindowsDownloadIo io) {
      // A Windows account may not create symlinks. Publish a checked copy
      // without replacing anything, including a junction or dangling link.
      if (p.basename(name) != name || name == '.' || name == '..') {
        throw StateError('Invalid model name');
      }
      ensureTrustedDir(linkDir);
      if (_lexists(link)) return;
      final source = io.openAt(-100, target, 0);
      try {
        final tmp = p.join(
          linkDir,
          '.model-$pid-${math.Random.secure().nextInt(1 << 32)}.part',
        );
        final dest = io.openAt(-100, tmp, 0xc2);
        try {
          try {
            final size = io.statFull(source).size;
            for (var offset = 0; offset < size;) {
              final block = io.readAt(source, offset, 1024 * 1024);
              if (block.isEmpty) throw StateError('Incomplete model');
              io.write(dest, block);
              offset += block.length;
            }
            io.sync(dest);
            io.publish(
              tmp,
              link,
              io.statFull(dest).identity,
              discardOnConflict: true,
            );
          } catch (_) {
            io.discard(dest);
            rethrow;
          }
        } finally {
          io.close(dest);
        }
      } finally {
        io.close(source);
      }
      return;
    }
    final info = posix.lstatOwn(link);
    if (info == null) {
      Link(link).createSync(target);
      return;
    }
    final isLink = info.mode & 0xf000 == 0xa000;
    if (!isLink || info.uid != posix.uid) return;
    try {
      Link(link).resolveSymbolicLinksSync();
      return; // a live link: left alone
    } on FileSystemException catch (error) {
      final code = error.osError?.errorCode;
      if (code != 2 && code != 20) return; // not plainly missing: left alone
    }
    final tmp = p.join(
      linkDir,
      '.link-$pid-${math.Random.secure().nextInt(1 << 32)}.tmp',
    );
    try {
      Link(tmp).createSync(target);
      Link(tmp).renameSync(link);
    } on FileSystemException {
      try {
        if (posix.lstatOwn(tmp) != null) Link(tmp).deleteSync();
      } on FileSystemException {
        // the original error matters
      }
      rethrow;
    }
  }

  /// models_ctl.download_gguf: every part, pinned to the repo's commit and
  /// SHA-256, into the target folder (the same file already there is kept,
  /// any other file of that name stops it), then the links.
  Future<String?> downloadGguf(
    String key,
    String modelsDir,
    String repo,
    Map<String, dynamic> entry,
    Progress progress, {
    String? into,
  }) async {
    final String folder;
    final String? linkDir;
    if (into != null && into.isNotEmpty) {
      folder = into;
      if (modelsDir.isNotEmpty) {
        final realInto = Directory(into).existsSync()
            ? Directory(into).resolveSymbolicLinksSync()
            : p.normalize(into);
        final realModels = Directory(modelsDir).existsSync()
            ? Directory(modelsDir).resolveSymbolicLinksSync()
            : p.normalize(modelsDir);
        final layout =
            '${(providerFacts['engines'] as Map)[key]?['layout'] ?? ''}';
        linkDir = layout == 'flat' && realInto != realModels ? modelsDir : null;
      } else {
        linkDir = null;
      }
    } else {
      if (modelsDir.isEmpty) {
        throw const FormatException('Provider has no model destination');
      }
      final target = ggufTarget(key, modelsDir, repo);
      folder = target.$1;
      linkDir = target.$2;
    }
    ensureTrustedDir(folder);
    if (linkDir != null) ensureTrustedDir(linkDir);
    // The exact revision of the repo and each part's SHA-256: what is kept,
    // resumed or downloaded is bound to those bytes, never to a name alone.
    final (revision, parts) = await pinnedParts(repo, entry);
    final paths = [for (final part in parts) part.$1];
    final total = parts.fold<int>(0, (sum, part) => sum + part.$2);
    // The size the download was offered and chosen with: a repo changed since
    // (or a site answering differently) stops it.
    final offered = entry['size'];
    if (offered is int && offered > 0 && total != offered) {
      throw StateError(
        '$repo changed since its files were listed; look at its files again',
      );
    }
    // Before anything is downloaded: a file of that name in the folder must
    // be this very file (kept); any other file stops it, nothing is replaced.
    final have = <String>{};
    for (final (path, size, digest) in parts) {
      final target = p.join(folder, p.basename(path));
      if (!_lexists(target)) continue;
      if (!sameBytes(target, size, digest)) {
        throw TargetExists(
          '$folder already has another file named ${p.basename(target)}; it was left as it is. '
          'Move or rename it, or choose another folder',
        );
      }
      have.add(target);
    }
    var done = 0;
    String? first;
    for (final (path, size, digest) in parts) {
      final target = p.join(folder, p.basename(path));
      first ??= target;
      if (!have.contains(target)) {
        await download(
          '${hub.base}/$repo/resolve/$revision/${pyQuote(path)}',
          target,
          size,
          progress,
          doneBefore: done,
          total: total,
          sha256: digest,
          replace: false,
        );
      }
      done += size;
    }
    if (linkDir != null) {
      for (final path in paths) {
        linkInto(linkDir, p.basename(path), p.join(folder, p.basename(path)));
      }
    }
    return first;
  }

  /// model_layout.model_dir_name: `local/<this>` for a loose file.
  static String modelDirName(String fileName) {
    var stem = fileName.toLowerCase().endsWith('.gguf')
        ? fileName.substring(0, fileName.length - 5)
        : fileName;
    stem = stem.replaceFirst(
      RegExp(r'-\d{5}-of-\d{5}$', caseSensitive: false),
      '',
    );
    stem = stem
        .replaceAll(RegExp(r'[^A-Za-z0-9._ -]+'), '-')
        .replaceFirst(RegExp(r'^[ .\-]+'), '')
        .replaceFirst(RegExp(r'[ .\-]+$'), '');
    if (stem.isEmpty) stem = 'model';
    return stem.length > 120 ? stem.substring(0, 120) : stem;
  }

  List<String> _glob(String folder, bool Function(String name) matches) {
    try {
      return [
        for (final e in Directory(folder).listSync(followLinks: false))
          if (!p.basename(e.path).startsWith('.') &&
              matches(p.basename(e.path)))
            e.path,
      ];
    } on FileSystemException {
      return [];
    }
  }

  /// models_ctl.add_local: a GGUF on this PC as a model without a second
  /// copy (a hard link on the same disk, else a symbolic one).
  String addLocal(String key, String modelsDir, String path) {
    final file = realpathLoose(path);
    if (!FileSystemEntity.isFileSync(file) ||
        !p.basename(file).toLowerCase().endsWith('.gguf')) {
      throw const FormatException('not a GGUF file');
    }
    var parts = [file];
    final split = _split.firstMatch(p.basename(file));
    if (split != null) {
      final pattern = RegExp(
        '^${RegExp.escape(split[1]!)}-.*-of-${RegExp.escape(split[3]!)}\\.gguf\$',
      );
      parts = _glob(p.dirname(file), pattern.hasMatch)..sort();
    }
    String folder;
    if (modelLayout(key) == 'publisher') {
      folder = p.join(modelsDir, 'local', modelDirName(p.basename(file)));
      parts.addAll(
        _glob(
          p.dirname(file),
          (n) => n.endsWith('.gguf') && n.toLowerCase().contains('mmproj'),
        ),
      );
    } else {
      final (target, linkDir) = ggufTarget(key, modelsDir, 'local/x');
      folder = linkDir ?? target;
    }
    Directory(folder).createSync(recursive: true);
    for (final part in parts) {
      final target = p.join(folder, p.basename(part));
      if (_lexists(target)) continue;
      if (!posix.hardLink(part, target)) Link(target).createSync(part);
    }
    return p.join(folder, p.basename(file));
  }

  /// loopback.require_own_listener.
  static void requireOwnListener(int port, int uid) {
    final owners = loopbackListeners(port);
    if (owners.isEmpty) throw const SocketException('not running');
    if (owners.any((o) => o != uid)) {
      throw StateError('port $port belongs to another user account');
    }
  }

  static int _port(String address, {int fallback = 11434}) {
    final value = address.substring(address.lastIndexOf(':') + 1);
    return value.isEmpty ? fallback : int.parse(value);
  }

  /// models_ctl.ollama_create: `ollama create` from a Modelfile naming the
  /// file; the model's name is the file's, lower case.
  Future<String> ollamaCreate(String path, String address) async {
    final file = realpathLoose(path);
    if (!FileSystemEntity.isFileSync(file) ||
        !p.basename(file).toLowerCase().endsWith('.gguf')) {
      throw const FormatException('not a GGUF file');
    }
    if (RegExp(r'["\\\x00-\x1f\x7f]').hasMatch(file)) {
      throw const FormatException(
        "the file's path has quotes, backslashes or control characters; rename it first",
      );
    }
    var base = p.basename(file).replaceFirstMapped(_split, (m) => m[1]!);
    base = base.toLowerCase();
    if (base.endsWith('.gguf')) base = base.substring(0, base.length - 5);
    var name = base
        .replaceAll(RegExp(r'[^a-z0-9._-]+'), '-')
        .replaceFirst(RegExp(r'^[\-._]+'), '')
        .replaceFirst(RegExp(r'[\-._]+$'), '');
    if (name.isEmpty) name = 'model';
    if (name.length > 100) name = name.substring(0, 100);
    final port = _port(address);
    requireOwnListener(port, posix.uid);
    final binary = _which('ollama');
    if (binary == null) throw StateError('ollama is not installed');
    final tmp = Directory.systemTemp.createTempSync('maprisma-');
    try {
      final modelfile = p.join(tmp.path, 'Modelfile');
      File(modelfile).writeAsStringSync('FROM ${pyJsonDumps(file)}\n');
      final (out, ok) = await boundedOutput(
        [binary, 'create', name, '-f', modelfile],
        timeout: const Duration(seconds: 3600),
        mergeStderr: true,
        environment: {'OLLAMA_HOST': '127.0.0.1:$port'},
      );
      if (!ok) {
        final text = utf8.decode(out, allowMalformed: true).trim();
        throw StateError(
          text.isEmpty
              ? 'ollama create failed'
              : text.substring(math.max(0, text.length - 300)),
        );
      }
    } finally {
      tmp.deleteSync(recursive: true);
    }
    return name;
  }

  static String? _which(String binary) =>
      whichIn(binary, Platform.environment['PATH']);

  /// models_ctl.ollama_name_for: `hf.co/<repo>:<quant>`.
  static String ollamaNameFor(String repo, Map<String, dynamic> entry) =>
      'hf.co/$repo${'${entry['quant']}'.isNotEmpty ? ':${entry['quant']}' : ''}';

  /// The client selects a basename, so two folders with the same basename
  /// cannot be distinguished. Check all rows, including those past the UI cap.
  static String downloadProblem(
    Map<String, dynamic> entry,
    List<Map<String, dynamic>> entries,
  ) {
    if (entries.where((e) => e['name'] == entry['name']).length > 1) {
      return 'ambiguous';
    }
    // ModelHub groups by full path stem and sorts zero-padded shard numbers.
    final paths = entry['paths'] as List;
    if (paths.isEmpty) return 'incomplete';
    for (var i = 0; i < paths.length; i++) {
      final shard = ModelHub.splitRe.firstMatch(paths[i] as String);
      if (shard == null) return paths.length == 1 ? '' : 'incomplete';
      if (int.parse(shard[2]!) != i + 1 ||
          int.parse(shard[3]!) != paths.length) {
        return 'incomplete';
      }
    }
    return '';
  }

  /// models_ctl.ollama_pull_problem: why Ollama cannot pull this file.
  static String ollamaPullProblem(
    Map<String, dynamic> entry,
    List<Map<String, dynamic>> entries,
  ) {
    final paths = entry['paths'] as List;
    if (paths.length != 1) return 'split';
    if ((paths.first as String).contains('/')) return 'folder';
    final quant = '${entry['quant']}';
    if (quant.isEmpty) return 'tag';
    final same = entries.where(
      (e) => '${e['quant']}'.toUpperCase() == quant.toUpperCase(),
    );
    return same.length > 1 ? 'tag' : '';
  }

  static const pullDeadline = Duration(hours: 12);

  /// models_ctl.ollama_pull: Ollama's own download, its progress lines read
  /// within one deadline (headers in 30 s, no silence over 120 s).
  Future<void> ollamaPull(
    String name,
    String address,
    Progress progress,
  ) async {
    name = name.trim();
    if (!ModelHub.ollamaNameRe.hasMatch(name) || name.contains('..')) {
      throw const FormatException(
        'not a model name (e.g. qwen3:8b or hf.co/<user>/<repo>:Q4_K_M)',
      );
    }
    final port = _port(address);
    requireOwnListener(port, posix.uid);
    final started = DateTime.now();
    final deadline = started.add(pullDeadline);
    final client = localProviderClient(port, const Duration(seconds: 10));
    try {
      final request = await client
          .postUrl(Uri.parse('http://127.0.0.1:$port/api/pull'))
          .timeout(const Duration(seconds: 30));
      final body = utf8.encode(jsonEncode({'model': name, 'stream': true}));
      request.followRedirects = false;
      request.persistentConnection = false;
      request.headers.contentType = ContentType.json;
      request.contentLength = body.length;
      request.add(body);
      final response = await request.close().timeout(
        const Duration(seconds: 30),
      );
      if (response.statusCode < 200 || response.statusCode >= 300) {
        throw StateError('the server answered ${response.statusCode}');
      }
      final pending = <int>[];
      var lines = 0;
      final stream = response.timeout(
        const Duration(seconds: 120),
        onTimeout: (sink) =>
            sink.addError(TimeoutException('no answer for 120 s')),
      );
      await for (final chunk in stream) {
        if (DateTime.now().isAfter(deadline)) {
          throw StateError('the download took too long');
        }
        pending.addAll(chunk);
        while (true) {
          final end = pending.indexOf(10);
          if (end < 0) {
            if (pending.length > 65536) {
              throw const FormatException('a reply line over 65536 bytes');
            }
            break;
          }
          if (end + 1 > 65536) {
            throw const FormatException('a reply line over 65536 bytes');
          }
          final raw = pending.sublist(0, end + 1);
          pending.removeRange(0, end + 1);
          if (++lines > 200000) {
            throw const FormatException('more than 200000 reply lines');
          }
          if (_pullLine(raw, progress)) return;
        }
      }
      if (pending.isNotEmpty && _pullLine(pending, progress)) return;
    } on TimeoutException catch (error) {
      throw StateError('the download took too long ($error)');
    } finally {
      client.close(force: true);
    }
    throw StateError('the download stopped before it was finished');
  }

  /// One progress line of a pull; true when it says success.
  static bool _pullLine(List<int> raw, Progress progress) {
    dynamic line;
    try {
      line = jsonDecode(utf8.decode(raw, allowMalformed: true));
    } on FormatException {
      return false;
    }
    if (line is! Map) return false;
    if (pyTruthy(line['error'])) {
      final text = '${line['error']}';
      throw StateError(text.length > 2000 ? text.substring(0, 2000) : text);
    }
    final total = line['total'], completed = line['completed'];
    final fraction = total is int && total > 0 && completed is int
        ? completed / total
        : 0.0;
    final status = line.containsKey('status') ? pyStr(line['status']) : '';
    progress(fraction, status.length > 120 ? status.substring(0, 120) : status);
    return line['status'] == 'success';
  }
}
