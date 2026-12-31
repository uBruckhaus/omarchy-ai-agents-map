import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:crypto/crypto.dart';
import 'package:path/path.dart' as p;

import '../protocol.dart';

const _credentialBasenames = {
  'auth.json',
  '.credentials.json',
  'credentials.json',
};

const _readOnlyKinds = {'read', 'search', 'think'};
const _editKinds = {'edit', 'delete', 'move'};
const _safeCommandPrefixes = [
  'cargo build',
  'cargo test',
  'cargo check',
  'cargo clippy',
  'cargo fmt',
  'flutter test',
  'flutter analyze',
  'flutter pub get',
  'flutter build',
  'dart test',
  'dart analyze',
  'dart format',
  'dart pub get',
  'npm test',
  'npm run test',
  'npm run build',
  'pnpm test',
  'pnpm run build',
  'make',
  'python3 -m unittest',
  'python3 -m pytest',
  'pytest',
  'git status',
  'git diff',
  'git log',
  'git show',
  'git add',
  'git commit',
  'git rev-parse',
  'git branch',
];

String _resolveWithExistingAncestor(String target) {
  var current = p.normalize(target);
  final suffix = <String>[];
  while (true) {
    final type = FileSystemEntity.typeSync(current, followLinks: false);
    if (type != FileSystemEntityType.notFound) {
      final resolved = type == FileSystemEntityType.link
          ? File(current).resolveSymbolicLinksSync()
          : Directory(current).existsSync()
          ? Directory(current).resolveSymbolicLinksSync()
          : File(current).resolveSymbolicLinksSync();
      return suffix.isEmpty
          ? p.normalize(resolved)
          : p.normalize(p.joinAll([resolved, ...suffix.reversed]));
    }
    final parent = p.dirname(current);
    if (parent == current) break;
    suffix.add(p.basename(current));
    current = parent;
  }
  return p.normalize(target);
}

String _normalizeComparisonPath(String path) {
  if (Platform.isWindows && path.length >= 2 && path[1] == ':') {
    return '${path[0].toUpperCase()}${path.substring(1)}';
  }
  return path;
}

/// Resolves [requested] inside [root] using canonical symlink resolution and
/// rejects escapes, credential basenames, and `.git` internal writes.
String resolveConfinedPath(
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
  final rootCmp = _normalizeComparisonPath(canonicalRoot);
  final candidate = p.isAbsolute(requested)
      ? p.normalize(requested)
      : p.normalize(p.join(canonicalRoot, requested));
  late final String resolved;
  try {
    resolved = _resolveWithExistingAncestor(candidate);
  } on FileSystemException {
    throw ServiceError('acp_path_forbidden');
  }
  final resolvedCmp = _normalizeComparisonPath(resolved);
  if (resolvedCmp != rootCmp && !p.isWithin(rootCmp, resolvedCmp)) {
    throw ServiceError('acp_path_forbidden');
  }
  if (_credentialBasenames.contains(p.basename(resolved).toLowerCase())) {
    throw ServiceError('acp_path_forbidden');
  }
  final rel = resolvedCmp == rootCmp
      ? ''
      : p.relative(resolved, from: canonicalRoot);
  final parts = rel.isEmpty ? const <String>[] : p.split(rel);
  if (write && parts.any((seg) => seg.toLowerCase() == '.git')) {
    throw ServiceError('acp_path_forbidden');
  }
  return resolved;
}

enum AcpDecision { allowOnce, allowForRun, deny }

typedef AcpPermissionEscalation =
    Future<AcpDecision> Function(Map<String, dynamic> request);

/// Evaluates incoming ACP `session/request_permission` tool calls against
/// Maprisma's assignment access level, path confinement, and human escalation.
final class AcpPermissionBroker {
  AcpPermissionBroker({
    required this.access,
    required this.role,
    required this.phase,
    required this.allowPush,
    required this.effectiveCwd,
    required this.headless,
    this.extraPaths = const [],
    this.escalationPolicy = 'ask',
    this.terminalSandboxEnforced = false,
    this.fullAccessConfirmed = false,
    this.onAskUser,
  });

  final String access;
  final String role;
  final String phase;
  final bool allowPush;
  final String effectiveCwd;
  final List<String> extraPaths;
  final String escalationPolicy;
  final bool terminalSandboxEnforced;
  final bool fullAccessConfirmed;
  final bool headless;
  final AcpPermissionEscalation? onAskUser;

  /// Ephemeral in-memory approvals granted via "Allow for run" for this
  /// single assignment only.
  final _allowedKeys = <String>{};

  bool get isFullUnrestricted =>
      access == 'full-unrestricted' &&
      fullAccessConfirmed &&
      phase != 'planning' &&
      role != 'reviewer';

  bool get canEditInProject =>
      phase != 'planning' &&
      role != 'reviewer' &&
      (access == 'project-edit' ||
          access == 'project-commands' ||
          access == 'project-autonomous' ||
          isFullUnrestricted);

  bool _pathAllowed(String candidate, {required bool write}) {
    if (isFullUnrestricted) return true;
    for (final root in [effectiveCwd, ...extraPaths]) {
      if (root.isEmpty) continue;
      try {
        resolveConfinedPath(root, candidate, write: write);
        return true;
      } on ServiceError {
        continue;
      }
    }
    return false;
  }

  static String normalizedKind(Map<String, dynamic> toolCall) {
    final raw = '${toolCall['kind'] ?? ''}'.trim().toLowerCase();
    if (raw.isNotEmpty) return raw;
    final title = '${toolCall['title'] ?? ''}'.trim().toLowerCase();
    if (title.contains('read') || title.contains('grep')) return 'read';
    if (title.contains('edit') || title.contains('write')) return 'edit';
    if (title.contains('bash') ||
        title.contains('shell') ||
        title.contains('exec') ||
        title.contains('command')) {
      return 'execute';
    }
    return 'other';
  }

  static String? commandText(Map<String, dynamic> toolCall) {
    final rawInput = toolCall['rawInput'];
    if (rawInput is Map) {
      for (final key in const ['command', 'cmd', 'script']) {
        final v = rawInput[key];
        if (v is String && v.trim().isNotEmpty) return v.trim();
      }
      if (rawInput['argv'] is List) {
        return (rawInput['argv'] as List).join(' ').trim();
      }
    } else if (rawInput is String && rawInput.trim().isNotEmpty) {
      return rawInput.trim();
    }
    final title = '${toolCall['title'] ?? ''}'.trim();
    return title.isEmpty ? null : title;
  }

  static bool _containsGitPush(String cmd) => RegExp(
    r'(^|[;&|]\s*|\s)git\s+(?:-[Cc]\s+\S+\s+)*push(?:\s|$)',
  ).hasMatch(cmd);

  static bool _isPrivilegeOrRootEscape(String cmd) => RegExp(
    r'(^|[;&|]\s*)(?:sudo|pkexec|doas|su|runas|gsudo)\b|rm\s+-rf\s+/(\s|$)',
    caseSensitive: false,
  ).hasMatch(cmd);

  static const _unsafeArgFlags = {
    '-f',
    '--file',
    '--makefile',
    '-c',
    '-C',
    '--config',
    '--config-env',
    '--exec-path',
    '--git-dir',
    '--work-tree',
    '--output',
    '--ext-diff',
    '--textconv',
    '-e',
    '--eval',
  };

  static const _autonomousExtraPrefixes = [
    'rg',
    'fd',
    'ls',
    'find',
    'cat',
    'head',
    'tail',
    'wc',
    'diff',
    'mkdir',
    'touch',
    'tools/test-changed',
    './tools/test-changed',
    './build.sh',
    './install.sh',
  ];

  static const _sensitiveParts = [
    '.ssh',
    '.gnupg',
    '.aws',
    '.kube',
    'auth.json',
    '.credentials.json',
    'credentials.json',
  ];

  static bool _isKnownSafeCommand(String cmd) {
    final trimmed = cmd.trim();
    if (trimmed.isEmpty ||
        trimmed.contains('\n') ||
        trimmed.contains('&&') ||
        trimmed.contains('||') ||
        trimmed.contains(';') ||
        trimmed.contains('|') ||
        trimmed.contains('`') ||
        trimmed.contains(r'$(') ||
        trimmed.contains('>') ||
        trimmed.contains('<')) {
      return false;
    }
    final tokens = trimmed.split(RegExp(r'\s+'));
    var matchedLen = 0;
    for (final prefix in _safeCommandPrefixes) {
      final parts = prefix.split(' ');
      if (tokens.length >= parts.length &&
          List.generate(parts.length, (i) => tokens[i]).join(' ') == prefix &&
          parts.length > matchedLen) {
        matchedLen = parts.length;
      }
    }
    if (matchedLen == 0) return false;
    for (final arg in tokens.skip(matchedLen)) {
      final flag = arg.split('=').first;
      if (_unsafeArgFlags.contains(flag)) return false;
      if (arg.length > 2 &&
          arg.startsWith('-') &&
          !arg.startsWith('--') &&
          const {'-f', '-c', '-C', '-e'}.contains(arg.substring(0, 2))) {
        return false;
      }
    }
    return true;
  }

  bool _isProjectConfinedCommand(String cmd) {
    final trimmed = cmd.trim();
    if (trimmed.isEmpty ||
        trimmed.contains('://') ||
        trimmed.contains('\n') ||
        trimmed.contains('&&') ||
        trimmed.contains('||') ||
        trimmed.contains(';') ||
        trimmed.contains('|') ||
        trimmed.contains('`') ||
        trimmed.contains(r'$(') ||
        trimmed.contains('>') ||
        trimmed.contains('<')) {
      return false;
    }
    final tokens = trimmed.split(RegExp(r'\s+'));
    final allPrefixes = [..._safeCommandPrefixes, ..._autonomousExtraPrefixes];
    final allowed = allPrefixes.any((prefix) {
      final parts = prefix.split(' ');
      return tokens.length >= parts.length &&
          List.generate(parts.length, (i) => tokens[i]).join(' ') == prefix;
    });
    if (!allowed) return false;
    for (final tok in tokens.skip(1)) {
      final flag = tok.split('=').first;
      if (_unsafeArgFlags.contains(flag)) return false;
      if (tok.startsWith('~') || _sensitiveParts.any(tok.contains)) {
        return false;
      }
      final candidate = tok.startsWith('-') && tok.contains('=')
          ? tok.substring(tok.indexOf('=') + 1)
          : (tok.startsWith('-') ? '' : tok);
      if (candidate.isNotEmpty &&
          (candidate.startsWith('/') ||
              candidate.startsWith('..') ||
              candidate.contains('/'))) {
        if (!_pathAllowed(candidate, write: false)) return false;
      }
    }
    return true;
  }

  List<String> _referencedPaths(Map<String, dynamic> toolCall) {
    final out = <String>[];
    final locations = toolCall['locations'];
    if (locations is List) {
      for (final loc in locations) {
        if (loc is Map && loc['path'] is String) {
          out.add(loc['path'] as String);
        }
      }
    }
    final rawInput = toolCall['rawInput'];
    if (rawInput is Map) {
      for (final key in const ['path', 'file_path', 'target', 'destination']) {
        final v = rawInput[key];
        if (v is String && v.isNotEmpty) out.add(v);
      }
    }
    return out;
  }

  Object? _canonical(Object? value) => switch (value) {
    Map() => {
      for (final key in value.keys.map((k) => '$k').toList()..sort())
        key: _canonical(value[key]),
    },
    List() => [for (final item in value) _canonical(item)],
    _ => value,
  };

  String _scopeKey(Map<String, dynamic> toolCall, String kind) {
    final paths = [
      for (final pth in _referencedPaths(toolCall)) p.normalize(pth),
    ]..sort();
    final payload = {
      'kind': kind,
      'name': '${toolCall['name'] ?? ''}'.trim(),
      'title': '${toolCall['title'] ?? ''}'.trim(),
      'command': commandText(toolCall) ?? '',
      'paths': paths,
      'rawInput': _canonical(toolCall['rawInput']),
    };
    return sha256.convert(utf8.encode(jsonEncode(payload))).toString();
  }

  Map<String, dynamic> _wireOutcome(AcpDecision decision, List options) {
    String? pick(List<String> preferredKinds) {
      for (final want in preferredKinds) {
        for (final opt in options) {
          if (opt is Map && opt['kind'] == want && opt['optionId'] is String) {
            return opt['optionId'] as String;
          }
        }
      }
      return null;
    }

    if (decision == AcpDecision.deny) {
      final optionId = pick(const ['reject_once', 'reject_always']);
      if (optionId == null) {
        return {
          'outcome': {'outcome': 'cancelled'},
        };
      }
      return {
        'outcome': {'outcome': 'selected', 'optionId': optionId},
      };
    }
    // Never select allow_always on the wire: one-time decisions and host-scoped
    // run grants stay enforced by Maprisma's own exact-argument cache.
    final optionId = pick(const ['allow_once']);
    if (optionId == null) {
      return {
        'outcome': {'outcome': 'cancelled'},
      };
    }
    return {
      'outcome': {'outcome': 'selected', 'optionId': optionId},
    };
  }

  /// Evaluates [params] (`toolCall`, `options`) and returns `{outcome, decision}`.
  Future<({Map<String, dynamic> response, AcpDecision decision, String reason})>
  evaluate(Map<String, dynamic> params) async {
    final toolCall = params['toolCall'] is Map
        ? Map<String, dynamic>.from(params['toolCall'] as Map)
        : <String, dynamic>{};
    final options = params['options'] is List
        ? params['options'] as List
        : const [];
    final kind = normalizedKind(toolCall);
    final isWrite = _editKinds.contains(kind);

    for (final candidate in _referencedPaths(toolCall)) {
      if (!_pathAllowed(candidate, write: isWrite)) {
        return (
          response: _wireOutcome(AcpDecision.deny, options),
          decision: AcpDecision.deny,
          reason: 'acp_path_forbidden',
        );
      }
    }

    if (phase == 'planning' || role == 'reviewer' || access == 'read-only') {
      final decision = _readOnlyKinds.contains(kind)
          ? AcpDecision.allowOnce
          : AcpDecision.deny;
      return (
        response: _wireOutcome(decision, options),
        decision: decision,
        reason: decision == AcpDecision.deny
            ? 'read_only_policy'
            : 'policy_allowed',
      );
    }

    if (_readOnlyKinds.contains(kind)) {
      return (
        response: _wireOutcome(AcpDecision.allowOnce, options),
        decision: AcpDecision.allowOnce,
        reason: 'policy_allowed',
      );
    }

    if (isWrite && canEditInProject) {
      return (
        response: _wireOutcome(AcpDecision.allowOnce, options),
        decision: AcpDecision.allowOnce,
        reason: 'policy_allowed',
      );
    }

    if (kind == 'execute') {
      final cmd = commandText(toolCall) ?? '';
      if (RegExp(r'rm\s+-rf\s+/(\s|$)').hasMatch(cmd)) {
        return (
          response: _wireOutcome(AcpDecision.deny, options),
          decision: AcpDecision.deny,
          reason: 'command_forbidden',
        );
      }
      if (isFullUnrestricted) {
        return (
          response: _wireOutcome(AcpDecision.allowOnce, options),
          decision: AcpDecision.allowOnce,
          reason: 'full_unrestricted_allowed',
        );
      }
      if (_containsGitPush(cmd)) {
        final decision =
            (access == 'project-commands' || access == 'project-autonomous') &&
                allowPush
            ? AcpDecision.allowOnce
            : AcpDecision.deny;
        return (
          response: _wireOutcome(decision, options),
          decision: decision,
          reason: decision == AcpDecision.allowOnce
              ? 'push_allowed'
              : 'git_push_disabled',
        );
      }
      if (_isPrivilegeOrRootEscape(cmd)) {
        return (
          response: _wireOutcome(AcpDecision.deny, options),
          decision: AcpDecision.deny,
          reason: 'command_forbidden',
        );
      }
      if ((access == 'project-commands' || access == 'project-autonomous') &&
          _isKnownSafeCommand(cmd)) {
        return (
          response: _wireOutcome(AcpDecision.allowOnce, options),
          decision: AcpDecision.allowOnce,
          reason: 'safe_command_allowed',
        );
      }
      if (access == 'project-autonomous' &&
          escalationPolicy == 'auto_in_project' &&
          terminalSandboxEnforced &&
          _isProjectConfinedCommand(cmd)) {
        return (
          response: _wireOutcome(AcpDecision.allowOnce, options),
          decision: AcpDecision.allowOnce,
          reason: 'autonomous_project_allowed',
        );
      }
      if (escalationPolicy == 'skip_and_report') {
        return (
          response: _wireOutcome(AcpDecision.deny, options),
          decision: AcpDecision.deny,
          reason: 'skipped_unattended',
        );
      }
    }

    final scope = _scopeKey(toolCall, kind);
    if (_allowedKeys.contains(scope)) {
      return (
        response: _wireOutcome(AcpDecision.allowForRun, options),
        decision: AcpDecision.allowForRun,
        reason: 'allowed_for_run',
      );
    }

    if (headless || onAskUser == null) {
      return (
        response: _wireOutcome(AcpDecision.deny, options),
        decision: AcpDecision.deny,
        reason: 'headless_policy_denied',
      );
    }

    final decision = await onAskUser!({
      'tool': '${toolCall['title'] ?? kind}',
      'kind': kind,
      if (commandText(toolCall) != null) 'command': commandText(toolCall),
      if (_referencedPaths(toolCall).isNotEmpty)
        'paths': _referencedPaths(toolCall),
      'options': [
        for (final opt in options)
          if (opt is Map) Map<String, dynamic>.from(opt),
      ],
    });
    if (decision == AcpDecision.allowForRun) {
      _allowedKeys.add(scope);
    }
    return (
      response: _wireOutcome(decision, options),
      decision: decision,
      reason: decision == AcpDecision.deny ? 'user_denied' : 'user_allowed',
    );
  }
}
