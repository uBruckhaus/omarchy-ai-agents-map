part of 'installers.dart';

// Restoring the current release must not replace its files. The directory
// keeps its unique suffix on disk, while version comparisons use the tag.
final _repairSuffix = RegExp(r'\.repair-[a-zA-Z0-9]+$');

List<int>? _versionParts(String key, String version, String build) {
  final suffix = build.isEmpty ? '' : '-$build';
  if (!version.endsWith(suffix)) return null;
  final tag = version.substring(0, version.length - suffix.length);
  if (!(key == 'llamacpp'
          ? RegExp(r'^b[0-9]{1,10}$')
          : RegExp(r'^v[0-9]{1,10}\.[0-9]{1,10}(\.[0-9]{1,10})?$'))
      .hasMatch(tag)) {
    return null;
  }
  final parts = tag.substring(1).split('.').map(int.parse).toList();
  while (parts.length < 3) {
    parts.add(0);
  }
  return parts;
}

extension _ProviderMaintenance on Installers {
  Map<String, dynamic> _status(Installer inst) {
    final key = inst.key;
    final path = whichIn(inst.command, host.path, absoluteOnly: true);
    final folder = inst.installedFolder();
    Map<String, dynamic> manual(String reason) => {
      'manual': true,
      'kind': 'runtime',
      'key': key,
      'name': inst.name,
      'path': folder ?? path ?? '',
      'reason': reason,
    };
    if (!const {'llamacpp', 'ollama', 'jan', 'koboldcpp'}.contains(key)) {
      return manual('unsupported');
    }
    if (folder == null) return manual('external');
    final scan = ProviderScans(files);
    final runtime = scan.scan().where((r) => r.key == key).firstOrNull;
    if (runtime == null) return manual('unsupported');
    if (runtime.running ||
        scan.processes().any(
          (p) => p.argv.isNotEmpty && p.argv.first.startsWith('$folder/'),
        )) {
      return manual('running');
    }
    final link = '${host.binDir}/${inst.command}';
    final current = '$folder/current';
    final px = host.posix;
    final bad = manual('unsafe');
    try {
      checkTrusted(host.binDir, px);
      if (path != null &&
          path != link &&
          File(path).resolveSymbolicLinksSync() !=
              File(link).resolveSymbolicLinksSync()) {
        return bad;
      }
      final raw = Link(current).targetSync();
      final version = inst.currentVersion();
      final build =
          inst.builds
              .where((b) => version.endsWith('-${b.$1}'))
              .firstOrNull
              ?.$1 ??
          '';
      if (inst.builds.isNotEmpty && build.isEmpty ||
          _versionParts(key, version, build) == null ||
          raw.replaceFirst(_repairSuffix, '') != version ||
          !inst.versions(folder).contains(raw)) {
        return bad;
      }
      final installed = '$folder/$raw';
      final binary = '$installed/${inst.binRel}';
      if (!ModelFiles(px).privateFolder(installed) ||
          Directory(installed).resolveSymbolicLinksSync() != installed ||
          realpathLoose(binary) != binary) {
        return bad;
      }
      final stamp = <String, dynamic>{};
      for (final file in [
        folder,
        link,
        current,
        installed,
        binary,
        '$folder/$marker',
        '$folder/$legacyMarker',
        ...inst.ownFiles,
      ]) {
        final stat = px.lstatFull(file);
        if (stat == null) {
          if (_lexists(file) ||
              file == folder ||
              file == link ||
              file == current ||
              file == installed) {
            return bad;
          }
          stamp[file] = null;
          continue;
        }
        if (stat.uid != px.uid ||
            (file == current || file == link
                ? !_isLink(file)
                : stat.mode & 0x12 != 0 || _isLink(file))) {
          return bad;
        }
        if (file == binary && stat.mode & 0xf000 != 0x8000) return bad;
        if (inst.ownFiles.contains(file) && inst.owns(file) != true) return bad;
        // Creating a unique staging directory changes the parent's mtime.
        stamp[file] = file == folder
            ? stat.signature.take(3).toList()
            : stat.signature;
      }
      final models = runtime.modelsDir.isEmpty
          ? null
          : files.expand(runtime.modelsDir);
      if (holds(installed, models)) return bad;
      final amd =
          key == 'ollama' &&
          Directory('$installed/lib/ollama/rocm').existsSync();
      return {
        'folder': folder,
        'current_version': version,
        'build': build,
        'models': models,
        'stamp': stamp,
        'rocm': amd,
      };
    } on FileSystemException {
      return bad;
    } on StateError {
      return bad;
    }
  }

  Future<Map<String, dynamic>> _maintenancePreview(Map selection) async {
    final operation = selection['maintenance'], key = selection['key'];
    if (selection['kind'] != 'runtime' ||
        key is! String ||
        !const {'update', 'repair'}.contains(operation) ||
        selection.keys.any(
          (k) => !const {
            'kind',
            'key',
            'maintenance',
            'install_root',
            'build',
          }.contains(k),
        ) ||
        selection.values.any((v) => v is! String) ||
        selection['install_root'] != null && selection['install_root'] != '' ||
        selection['build'] != null && selection['build'] != '') {
      throw const FormatException('Invalid provider maintenance selection');
    }
    final inst = find('runtime', key);
    if (inst == null) {
      final rt = ProviderScans(
        files,
      ).scan().where((r) => r.key == key).firstOrNull;
      if (rt == null) throw const FormatException('Unknown provider');
      return {
        'manual': true,
        'kind': 'runtime',
        'key': key,
        'name': rt.name,
        'path': '',
        'reason': 'unsupported',
      };
    }
    final status = _status(inst);
    if (status['manual'] == true) return status;
    final current = status['current_version'] as String;
    final build = status['build'] as String;
    // Keep the installed build even if the preferred GPU changed.
    final gpu = status['rocm'] == true
        ? Gpu(vendor: 'amd', name: 'AMD ROCm')
        : Gpu();
    final release =
        await (releaseLookup?.call(inst, gpu, build) ??
            inst.latest(gpu, build));
    final checked = Release.fromJson(release.toJson());
    if (checked.assets.isEmpty ||
        jsonEncode(checked.toJson()) != jsonEncode(release.toJson()) ||
        checked.assets.any(
          (a) =>
              a.$3 <= 0 ||
              !checked.digests.containsKey(a.$1) ||
              a.$1 == '.' ||
              a.$1 == '..',
        )) {
      throw const FormatException('No complete checksummed release');
    }
    final old = _versionParts(key, current, build)!;
    final next = _versionParts(key, release.version, build);
    if (next == null) throw const FormatException('Invalid provider build');
    var compare = 0;
    for (var i = 0; i < old.length && compare == 0; i++) {
      compare = next[i].compareTo(old[i]);
    }
    if (compare < 0 || compare == 0 && operation == 'update') {
      return {
        'manual': true,
        'name': inst.name,
        'kind': 'runtime',
        'key': key,
        'path': status['folder'],
        'reason': compare < 0 ? 'downgrade' : 'current',
      };
    }
    if (jsonEncode(_status(inst)) != jsonEncode(status)) {
      throw const FormatException('Provider changed; preview again');
    }
    return {
      'version': 1,
      'selection': {'kind': 'runtime', 'key': key, 'maintenance': operation},
      'name': inst.name,
      'builds': [],
      'maintenance': operation,
      'release': release.toJson(),
      'gpu': gpu.toJson(),
      'status': status,
      'folder': status['folder'],
      'models': status['models'],
      'current_version': current,
      'install_folder': status['folder'],
      'source': {'has_service': false},
    };
  }

  Future<Map<String, dynamic>> _maintain(Map record, Progress progress) async {
    final selection = record['selection'] as Map;
    final inst = find('runtime', selection['key'])!;
    final folder = record['folder'] as String;
    final release = Release.fromJson(record['release'] as Map);
    final px = host.posix;
    final lock = px.openAt(-100, folder, Posix.directory | Posix.noFollow);
    if (!px.tryFlock(lock, shared: false)) {
      px.close(lock);
      throw const FormatException('Provider installation is busy');
    }
    void check() {
      if (jsonEncode(_status(inst)) != jsonEncode(record['status'])) {
        throw const FormatException('Provider changed; preview again');
      }
    }

    try {
      check();
      final work = Directory(folder).createTempSync('.maprisma-stage-');
      final workId = px.lstatOwn(work.path)?.identity;
      try {
        final partial = '${work.path}/tree';
        final downloads = '${work.path}/downloads';
        await inst._stageRelease(release, downloads, partial, progress, () {});
        final binary = '$partial/${inst.binRel}';
        final st = px.lstatOwn(binary);
        if (st == null ||
            st.mode & 0xf000 != 0x8000 ||
            st.mode & 0x49 == 0 ||
            st.mode & 0x12 != 0 ||
            st.uid != px.uid ||
            File(binary).resolveSymbolicLinksSync() != binary) {
          throw const FormatException('Release executable unavailable');
        }
        check();
        final version = release.version;
        final name = version == record['current_version']
            ? '$version.repair-${p.basename(work.path).split('-').last}'
            : version;
        final target = '$folder/$name';
        final fresh = Link('${work.path}/current')..createSync(name);
        final ownerPath = '$folder/$marker';
        final oldMarker = _lexists(ownerPath)
            ? px.readRegular(ownerPath, 65536)
            : null;
        final data = inst.readMarker(folder)!;
        final listed = data['versions'] is List
            ? data['versions'] as List
            : inst.versions(folder);
        final updated = {
          ...data,
          'versions': [...listed, name],
        };
        final text = '${jsonEncode(updated)}\n';
        if (utf8.encode(text).length > 65536 ||
            px.renameNoReplace(partial, target) != 0) {
          throw const FormatException('Provider release folder is in use');
        }
        // The atomic link switch is last. Earlier versions and all user
        // service, model and environment files stay in place for rollback.
        var marked = false;
        try {
          px.replaceFile(
            ownerPath,
            utf8.encode(text),
            0x180,
            beforeRename: (_, _) => check(),
          );
          marked = true;
          final currentPath = '$folder/current';
          if (jsonEncode(px.lstatFull(currentPath)?.signature) !=
              jsonEncode(record['status']['stamp'][currentPath])) {
            throw const FormatException('Provider changed; preview again');
          }
          fresh.renameSync(currentPath);
        } on Object {
          if (marked && utf8.decode(px.readRegular(ownerPath, 65536)) == text) {
            if (oldMarker == null) {
              File(ownerPath).deleteSync();
            } else {
              px.replaceFile(ownerPath, oldMarker, 0x180);
            }
          }
          if (px.renameNoReplace(target, partial) != 0) {
            throw StateError('Staged provider release retained');
          }
          rethrow;
        }
        return {
          'ok': true,
          'kind': 'runtime',
          'key': inst.key,
          'version': version,
        };
      } finally {
        if (workId != null &&
            jsonEncode(px.lstatOwn(work.path)?.identity) ==
                jsonEncode(workId)) {
          work.deleteSync(recursive: true);
        }
      }
    } finally {
      px.closeLockedDirectory(lock);
    }
  }
}
