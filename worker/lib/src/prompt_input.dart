import 'dart:async';
import 'dart:convert';
import 'dart:io';
import 'dart:math' show Random;

import 'package:path/path.dart' as p;

import 'features/portable_posix.dart';
import 'posix_ffi.dart';
import 'features/windows_history_io.dart';
import 'windows_config.dart';

/// How a prompt reaches an agent (Maprisma 2.2.4): never in its process
/// arguments, which every local account can read in `/proc/<pid>/cmdline`.
///
/// - A run without a terminal ([ask], [research], [project], [rewrite],
///   [advise]) sends the prompt on the agent's stdin: `stdin = true` (the
///   text, UTF-8) or `stdin = "agy-stream-json"` (one stream-json user event,
///   the answer as stream-json events, [agyStreamJsonAnswer]).
/// - An agent that cannot read stdin, and a [task] in a terminal tab (its
///   stdin is the terminal), gets a private file instead: `{prompt_file}` is
///   its path, `{prompt_file_instruction}` a fixed sentence naming it. Only
///   that path or sentence is ever in argv.
const promptPlaceholder = '{prompt}';
const promptFilePlaceholder = '{prompt_file}';
const promptFileInstructionPlaceholder = '{prompt_file_instruction}';
const promptFilePlaceholders = {
  promptFilePlaceholder,
  promptFileInstructionPlaceholder,
};
const agyStreamJson = 'agy-stream-json';

/// A table's `stdin` value when it says how the prompt goes on stdin.
bool validPromptStdin(Object? value) => value == true || value == agyStreamJson;

/// The bytes an agent gets on stdin for [prompt] (NULs dropped): the text,
/// or for agy one stream-json user event (JSON-encoded, newline-ended).
List<int> promptStdinBytes(String prompt, Object? mode) =>
    utf8.encode(promptStdinText(prompt, mode));

String promptStdinText(String prompt, Object? mode) {
  final clean = prompt.replaceAll('\x00', '');
  if (mode != agyStreamJson) return clean;
  return '${jsonEncode({
    'event': 'user',
    'message': {
      'role': 'user',
      'content': [
        {'type': 'text', 'text': clean},
      ],
    },
  })}\n';
}

/// agy's answer in its stream-json output: the `response` of the `result`
/// event when its status is SUCCESS; a FormatException with its error
/// otherwise; null while no result event has come. Other events (init,
/// step_update) and lines that are not JSON are ignored.
String? agyStreamJsonAnswer(String output) {
  String? answer;
  for (final line in const LineSplitter().convert(output)) {
    final text = line.trim();
    if (!text.startsWith('{')) continue;
    Object? event;
    try {
      event = jsonDecode(text);
    } on FormatException {
      continue;
    }
    if (event is! Map || event['event'] != 'result') continue;
    final result = event['result'];
    if (result is! Map) throw const FormatException('agy: no result');
    if (result['status'] != 'SUCCESS') {
      final error = result['error'];
      final message = error is Map ? error['message'] : error;
      throw FormatException(
        'agy: ${message is String && message.isNotEmpty ? message : result['status'] ?? 'failed'}',
      );
    }
    final response = result['response'];
    answer = response is String ? response : '';
  }
  return answer;
}

/// agy's stream-json output as the text a person reads: each result event's
/// response (or its error) and every line that is not JSON (its diagnostics,
/// such as a project's denied marker), nothing of the other events. Each
/// piece ends with a newline. A line longer than [maxLine] characters (an
/// event or a stream without newlines) is left out unread, with a short
/// note: what is kept never grows past [maxLine].
final class AgyStreamJsonText extends StreamTransformerBase<String, String> {
  const AgyStreamJsonText({
    this.maxLine = 1 << 20,
    this.onProgress,
    this.onUsage,
  });

  /// The longest line read, in UTF-16 code units (1 MiB of ASCII).
  final int maxLine;

  /// Optional callback invoked for intermediate `step_update` / `status`
  /// stream-json events without altering the emitted text output.
  final void Function(String progress)? onProgress;

  /// Optional callback invoked when a stream-json event carries usage or cost data.
  final void Function(Map<String, dynamic> usage)? onUsage;

  static String _leftOut(int maxLine) =>
      'agy: an output line longer than $maxLine characters was left out\n';

  static String? _progressText(Map event) {
    final kind = event['event'];
    if (kind != 'step_update' && kind != 'status') return null;
    final payload =
        event[kind] ?? event['step'] ?? event['status'] ?? event['message'];
    final raw = switch (payload) {
      String s => s,
      Map m =>
        '${m['title'] ?? m['step'] ?? m['tool'] ?? m['message'] ?? m['status'] ?? m['text'] ?? ''}',
      _ => '${event['message'] ?? event['text'] ?? ''}',
    };
    final clean = raw
        .replaceAll(RegExp(r'[\x00-\x1f\x7f-\x9f\u2028\u2029]'), ' ')
        .replaceAll(RegExp(r'\s+'), ' ')
        .trim();
    if (clean.isEmpty) return null;
    return clean.length > 200 ? '${clean.substring(0, 199)}…' : clean;
  }

  static Iterable<String> _line(
    String line, {
    void Function(String progress)? onProgress,
    void Function(Map<String, dynamic> usage)? onUsage,
  }) sync* {
    final text = line.endsWith('\r')
        ? line.substring(0, line.length - 1)
        : line;
    if (!text.trim().startsWith('{')) {
      if (text.trim().isNotEmpty) yield '$text\n';
      return;
    }
    if (onProgress != null || onUsage != null) {
      try {
        final decoded = jsonDecode(text.trim());
        if (decoded is Map) {
          if (onProgress != null) {
            final progress = _progressText(decoded);
            if (progress != null) onProgress(progress);
          }
          if (onUsage != null) {
            final map = Map<String, dynamic>.from(decoded);
            final result = map['result'];
            final hasUsage =
                map['usage'] is Map ||
                map['token_usage'] is Map ||
                map['usageMetadata'] is Map ||
                map['total_cost_usd'] is num ||
                map['cost_usd'] is num ||
                (result is Map &&
                    (result['usage'] is Map ||
                        result['stats'] is Map ||
                        result['total_cost_usd'] is num ||
                        result['cost_usd'] is num));
            if (hasUsage) onUsage(map);
          }
        }
      } on FormatException {
        // Ignore malformed intermediate JSON lines here; handled below.
      }
    }
    try {
      final answer = agyStreamJsonAnswer(text);
      if (answer != null && answer.isNotEmpty) yield '$answer\n';
    } on FormatException catch (error) {
      yield '${error.message}\n';
    }
  }

  @override
  Stream<String> bind(Stream<String> stream) async* {
    final line = StringBuffer();
    var dropping = false;
    await for (final chunk in stream) {
      final out = <String>[];
      var start = 0;
      while (start <= chunk.length) {
        final end = chunk.indexOf('\n', start);
        final piece = chunk.substring(start, end < 0 ? chunk.length : end);
        if (!dropping) {
          if (line.length + piece.length > maxLine) {
            dropping = true;
            line.clear();
          } else {
            line.write(piece);
          }
        }
        if (end < 0) break;
        if (dropping) {
          out.add(_leftOut(maxLine));
        } else {
          out.addAll(
            _line(line.toString(), onProgress: onProgress, onUsage: onUsage),
          );
        }
        line.clear();
        dropping = false;
        start = end + 1;
      }
      if (out.isNotEmpty) yield* Stream.fromIterable(out);
    }
    if (dropping) {
      yield _leftOut(maxLine);
    } else if (line.isNotEmpty) {
      yield* Stream.fromIterable(
        _line(line.toString(), onProgress: onProgress, onUsage: onUsage),
      );
    }
  }
}

/// The fixed sentence a `{prompt_file_instruction}` becomes: no word of the
/// prompt, only where it is.
String promptFileInstruction(String path) =>
    'Your task is in $path. Read that file and follow it.';

/// [argv] with `{prompt_file}` and `{prompt_file_instruction}` filled in for
/// the file at [path].
List<String> fillPromptFile(List<String> argv, String path) => [
  for (final a in argv)
    a == promptFilePlaceholder
        ? path
        : a == promptFileInstructionPlaceholder
        ? promptFileInstruction(path)
        : a,
];

/// A look-up's argv (its adapter's [research], the agent's [binary] first):
/// only `{schema}` is filled in; the prompt goes on stdin. An argv that would
/// carry the prompt is refused (the loader drops such a table already).
List<String> researchArgv(
  List<String> research,
  String binary,
  String schemaFile,
) {
  if (research.isEmpty) throw const FormatException('No look-up command');
  if (research.any(
    (a) =>
        a.contains(promptPlaceholder) ||
        promptFilePlaceholders.any((f) => a.contains(f)),
  )) {
    throw const FormatException('The look-up would show its prompt');
  }
  return [
    binary,
    for (final a in research.skip(1)) a == '{schema}' ? schemaFile : a,
  ];
}

/// Where private prompt files wait: `$XDG_RUNTIME_DIR/maprisma/prompts`
/// (tmpfs, this account's only, gone at logout) when that folder is a real
/// folder (no link) of this account with mode 0700, as the XDG spec has it;
/// else [fallback] (the app's private state folder). [folder]: another
/// folder there (the local helper's runs: `helper-runs`).
String promptFilesDir(
  Map<String, String> env,
  String fallback, {
  Posix? posix,
  String folder = 'prompts',
}) {
  if (!Platform.isLinux) return fallback;
  final runtime = env['XDG_RUNTIME_DIR'] ?? '';
  if (runtime.isEmpty || !p.isAbsolute(runtime)) return fallback;
  final normRuntime = p.normalize(runtime);
  final io = posix ?? Posix();
  final st = io.lstatOwn(normRuntime);
  if (st == null ||
      st.mode & 0xf000 != 0x4000 ||
      st.uid != io.uid ||
      st.mode & 0x1ff != 0x1c0) {
    return fallback;
  }
  return p.join(normRuntime, 'maprisma', folder);
}

/// [dir] pinned as a private prompt folder: created 0700 when missing (its
/// parents through [Posix.privateDirectory]'s trusted chain), never a link
/// itself, this account's, made 0700; its descriptor (the caller closes it).
/// Throws a FileSystemException otherwise: nothing is written, made 0700 or
/// removed through a folder that is not this one.
int pinPromptDir(String dir, Posix io) {
  final norm = p.normalize(dir);
  bool ours(
    ({int mode, int uid, int size, int nlink, List<int> identity}) st,
  ) => st.mode & 0xf000 == 0x4000 && st.uid == io.uid;
  final before = io.lstatOwn(norm);
  if (before != null && !ours(before)) {
    throw FileSystemException('Unsafe prompt folder', norm);
  }
  final fd = io.privateDirectory(norm);
  try {
    final pinned = io.statFull(fd);
    final now = io.lstatOwn(norm);
    if (!ours(pinned) ||
        now == null ||
        !ours(now) ||
        '${now.identity}' != '${pinned.identity}') {
      throw FileSystemException('Unsafe prompt folder', norm);
    }
    io.chmod(fd, 0x1c0);
    return fd;
  } catch (_) {
    io.close(fd);
    rethrow;
  }
}

/// A fresh 0600 file [name] in the pinned folder [dir] holding [bytes],
/// never through a link; one by that name is replaced.
void writePrivateFileAt(Posix io, int dir, String name, List<int> bytes) {
  try {
    io.unlinkAt(dir, name);
  } on FileSystemException {
    // not there
  }
  // O_WRONLY | O_CREAT | O_EXCL, never through a link.
  final file = io.openAt(dir, name, 1 | 0x40 | 0x80 | Posix.noFollow, 0x180);
  try {
    io.chmod(file, 0x180);
    io.write(file, bytes);
  } catch (_) {
    io.close(file);
    io.unlinkAt(dir, name);
    rethrow;
  }
  io.close(file);
}

/// Windows task tabs reuse their preview name. Other prompts use fresh names.
String writeWindowsPrompt(String prompt, String dir, {String? taskName}) {
  final norm = p.normalize(dir);
  if (taskName != null && !_windowsName.hasMatch(taskName)) {
    throw const FormatException('Invalid task name');
  }
  if (p.split(dir).contains('..')) {
    throw FileSystemException('Unsafe prompt folder', dir);
  }
  // Create a dedicated private leaf without changing existing directory ACLs.
  if (!Directory(norm).existsSync()) {
    try {
      createWindowsConfig(norm);
    } on FileSystemException {
      if (!Directory(norm).existsSync()) rethrow;
    }
  }
  return withPinnedWindowsDirectory(dir, () {
    _pruneWindows(norm, const Duration(hours: 24));
    final random = Random.secure();
    final name =
        taskName ??
        "${List.generate(16, (_) => random.nextInt(256).toRadixString(16).padLeft(2, '0')).join()}.md";
    final path = p.join(norm, name);
    createWindowsConfig(
      path,
      replace: taskName != null,
      bytes: utf8.encode(prompt.replaceAll('\x00', '')),
    );
    return path;
  });
}

/// The prompt in a fresh file (0600, random name, never through a link) in
/// [dir] (pinned with [pinPromptDir], old prompt files pruned first); its
/// path. The caller deletes it with [deletePromptFile] when the run has
/// ended.
String writePromptFile(String prompt, String dir, {Posix? posix}) {
  final norm = p.normalize(dir);
  if (Platform.isWindows) {
    return writeWindowsPrompt(prompt, dir);
  }
  final io = posix ?? (Platform.isLinux ? Posix() : PortablePosix());
  if (!Platform.isLinux && posix == null) {
    final folder = Directory(norm);
    if (!folder.existsSync()) folder.createSync(recursive: true);
    final random = Random.secure();
    final name =
        '${[for (var i = 0; i < 16; i++) random.nextInt(256).toRadixString(16).padLeft(2, '0')].join()}.md';
    final path = p.join(norm, name);
    io.atomicWrite(path, utf8.encode(prompt.replaceAll('\x00', '')));
    return path;
  }
  final fd = pinPromptDir(norm, io);
  try {
    pruneAt(io, fd);
    final random = Random.secure();
    final name =
        '${[for (var i = 0; i < 16; i++) random.nextInt(256).toRadixString(16).padLeft(2, '0')].join()}.md';
    writePrivateFileAt(
      io,
      fd,
      name,
      utf8.encode(prompt.replaceAll('\x00', '')),
    );
    return p.join(norm, name);
  } finally {
    io.close(fd);
  }
}

/// Removes a prompt file of [writePromptFile] (gone already: fine).
void deletePromptFile(String? path) {
  if (path == null) return;
  try {
    if (Platform.isWindows) {
      final folder = p.dirname(path);
      if (Directory(folder).existsSync()) {
        withPinnedWindowsDirectory(
          folder,
          () => _removeWindowsPrompt(path, null),
        );
      }
      return;
    }
    final type = FileSystemEntity.typeSync(path, followLinks: false);
    if (type == FileSystemEntityType.file) File(path).deleteSync();
  } on FileSystemException {
    // gone already
  }
}

// Restrict cleanup to Maprisma's random prompt names and owned regular files.
final _windowsName = RegExp(r"^[0-9a-f]{32}\.md$");
void _removeWindowsPrompt(String path, DateTime? cutoff) {
  if (!_windowsName.hasMatch(p.basename(path))) return;
  final info = WindowsHistoryIo().lstatFull(path);
  if (info == null || info.mode != 0x8000) return;
  if (cutoff != null &&
      info.sec * 1000000 + info.nsec ~/ 1000 >= cutoff.microsecondsSinceEpoch) {
    return;
  }
  File(path).deleteSync();
}

void _pruneWindows(String dir, Duration age) {
  final cutoff = DateTime.now().subtract(age);
  for (final entry in Directory(
    dir,
  ).listSync(followLinks: false).whereType<File>()) {
    try {
      _removeWindowsPrompt(entry.path, cutoff);
    } on FileSystemException {
      // A prompt may still be open.
    }
  }
}

/// Prompt files older than [age] in the pinned folder [dir]: this account's
/// regular `.md` files (looked at without following links), removed through
/// the folder's descriptor.
void pruneAt(Posix io, int dir, {Duration age = const Duration(hours: 24)}) {
  if (!Platform.isLinux) return;
  final cutoff = DateTime.now().subtract(age).microsecondsSinceEpoch * 1000;
  List<FileSystemEntity> entries;
  try {
    // The pinned folder itself, whatever its path points at now.
    entries = Directory('/proc/self/fd/$dir').listSync(followLinks: false);
  } on FileSystemException {
    return;
  }
  for (final entry in entries) {
    final name = p.basename(entry.path);
    if (!name.endsWith('.md')) continue;
    final st = io.statAt(dir, name);
    if (st == null ||
        st.mode & 0xf000 != 0x8000 ||
        st.uid != io.uid ||
        st.mtimeNs >= cutoff) {
      continue;
    }
    try {
      io.unlinkAt(dir, name);
    } on FileSystemException {
      // gone already
    }
  }
}

/// Prompt files older than [age] in [dir] (a run that never ended, a task
/// tab's file), when [dir] is a real private prompt folder of this account
/// ([pinPromptDir]); nothing when it is missing or not one.
void prunePromptFiles(
  String dir, {
  Duration age = const Duration(hours: 24),
  Posix? posix,
}) {
  final norm = p.normalize(dir);
  if (Platform.isWindows) {
    try {
      if (Directory(norm).existsSync()) {
        withPinnedWindowsDirectory(dir, () => _pruneWindows(norm, age));
      }
    } on FileSystemException {
      // Missing or unsafe prompt folder.
    }
    return;
  }
  if (!Platform.isLinux && posix == null) {
    final d = Directory(norm);
    if (!d.existsSync() ||
        FileSystemEntity.typeSync(norm, followLinks: false) ==
            FileSystemEntityType.link) {
      return;
    }
    final cutoff = DateTime.now().subtract(age);
    try {
      for (final ent in d.listSync(followLinks: false)) {
        if (ent is File && ent.path.endsWith('.md')) {
          final st = ent.statSync();
          if (st.modified.isBefore(cutoff)) {
            ent.deleteSync();
          }
        }
      }
    } on FileSystemException {
      // Best-effort cleanup.
    }
    return;
  }
  final io = posix ?? (Platform.isLinux ? Posix() : PortablePosix());
  final st = io.lstatOwn(norm);
  if (st == null || st.mode & 0xf000 != 0x4000 || st.uid != io.uid) return;
  int fd;
  try {
    fd = pinPromptDir(norm, io);
  } on FileSystemException {
    return;
  }
  try {
    pruneAt(io, fd, age: age);
  } finally {
    io.close(fd);
  }
}
