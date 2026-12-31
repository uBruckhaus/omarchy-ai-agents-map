part of 'ai_project_center.dart';

/// Personal templates share the project center's private directory and
/// exclusive writer lock. They are never loaded during discovery or launch.
/// Each operation is synchronous from the revision check to atomic rename.
extension _PromptLibrary on AiProjectCenterPlugin {
  static const _file = 'prompts.json';
  static const _limit = 768 * 1024;
  static const _fields = {'id', 'title', 'text', 'pinned'};

  static Map<String, dynamic> _entry(Map<String, dynamic> raw) {
    final id = raw['id'];
    if (id is! String ||
        !RegExp(r'^[0-9a-f]{32}$').hasMatch(id) ||
        raw['pinned'] is! bool ||
        raw.keys.any((key) => !_fields.contains(key))) {
      throw const FormatException('Invalid prompt');
    }
    return {
      'id': id,
      'title': AiProjectCenterPlugin._text(raw['title'], 120, required: true),
      'text': AiProjectCenterPlugin._text(raw['text'], 16384, required: true),
      'pinned': raw['pinned'],
    };
  }

  (int, List<Map<String, dynamic>>) _readLibrary(String path) {
    try {
      final info = _io.lstatOwn(path);
      if (info == null) return (0, <Map<String, dynamic>>[]);
      final fd = _io.openAt(
        _directoryFd!,
        _file,
        Posix.noFollow | Posix.nonBlock,
      );
      late final dynamic data;
      try {
        final stat = _io.statFull(fd);
        if (stat.mode & 0xf000 != 0x8000 ||
            stat.uid != _io.uid ||
            stat.nlink != 1 ||
            stat.size > _limit) {
          throw ServiceError('project_store_unavailable');
        }
        data = jsonDecode(utf8.decode(_io.readAt(fd, 0, stat.size)));
      } finally {
        _io.close(fd);
      }
      final revision = data['revision'] as int;
      final entries = data['prompts'] as List;
      if (data['version'] != 1 || revision < 1 || entries.length > 100) {
        throw const FormatException();
      }
      final prompts = [
        for (final item in entries) _entry(item as Map<String, dynamic>),
      ];
      if (prompts.map((e) => e['id']).toSet().length != prompts.length) {
        throw const FormatException();
      }
      return (revision, prompts);
    } on FileSystemException {
      throw ServiceError('project_store_unavailable');
    } on ServiceError {
      rethrow;
    } catch (_) {
      throw ServiceError('project_store_corrupt');
    }
  }

  Map<String, dynamic> _promptLibrary(
    String operation,
    Map<String, dynamic> params,
  ) {
    final path = p.join(directory, _file);
    final (revision, prompts) = _readLibrary(path);
    if (operation == 'prompts_list') {
      if (params.isNotEmpty) throw const FormatException();
      return {'revision': revision, 'prompts': prompts};
    }
    if (params['revision'] is! int || params['revision'] != revision) {
      throw ServiceError('project_changed');
    }
    final fields = Map.of(params)..remove('revision');
    final editing = fields.containsKey('id');
    final index = prompts.indexWhere((e) => e['id'] == fields['id']);
    if (editing && index < 0) throw ServiceError('project_changed');
    if (operation == 'prompts_delete') {
      if (!editing || fields.length != 1) throw const FormatException();
      prompts.removeAt(index);
    } else if (editing) {
      prompts[index] = _entry(fields);
    } else {
      if (prompts.length >= 100) throw ServiceError('project_store_full');
      prompts.add(_entry({...fields, 'id': AiProjectCenterPlugin._id()}));
    }
    final result = {'revision': revision + 1, 'prompts': prompts};
    final body = utf8.encode(jsonEncode({'version': 1, ...result}));
    if (body.length > _limit) throw ServiceError('project_store_full');
    try {
      _io.atomicWrite(path, body);
    } on FileSystemException {
      throw ServiceError('project_store_unavailable');
    }
    return result;
  }
}
