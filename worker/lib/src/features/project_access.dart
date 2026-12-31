/// Task 104: what a plan needs, what a team's access allows, and the steps a
/// run left undone. Pure functions; the project center calls them with its
/// profile snapshot.
library;

import 'dart:convert';
import 'dart:math' show max;

/// The needs a plan can list, in display order, and the capability each one
/// takes (adapters.dart: Adapter.projectCapabilities).
const projectNeeds = [
  'edit',
  'build',
  'test',
  'install',
  'commit',
  'push',
  'network',
];

const escalationPolicies = ['ask', 'auto_in_project', 'skip_and_report'];

/// Native highest-permission CLI argv for Maprisma Desktop Level 4 (`full-unrestricted`).
/// Only ever launched when the user explicitly confirms `full_access_confirmed = true`.
List<String>? fullAccessArgvFor(String agentId) => switch (agentId
    .trim()
    .toLowerCase()) {
  'claude' => const [
    'claude',
    '-p',
    '--dangerously-skip-permissions',
    '--strict-mcp-config',
  ],
  'codex' => const [
    'codex',
    '--ask-for-approval',
    'never',
    'exec',
    '--sandbox',
    'danger-full-access',
    '--skip-git-repo-check',
    '--color',
    'never',
    '-',
  ],
  'agy' => const [
    'agy',
    '--mode',
    'auto',
    '--settings',
    '{"toolPermission":"always-proceed","allowNonWorkspaceAccess":true}',
    '--input-format',
    'stream-json',
    '--output-format',
    'stream-json',
  ],
  'gemini' => const ['gemini', '--approval-mode', 'yolo'],
  'copilot' => const ['copilot', '-s', '--no-ask-user', '--allow-all-tools'],
  'pi' => const [
    'pi',
    '--print',
    '--offline',
    '--no-session',
    '--no-approve',
    '--tools',
    'read,bash,edit,write,grep,find,ls',
  ],
  'goose' => const [
    'goose',
    'run',
    '--no-session',
    '-q',
    '-i',
    '{prompt_file}',
  ],
  _ => null,
};

/// Honest enforcement classification for each coding agent.
Map<String, String> agentEnforcement(String command) => switch (command
    .trim()
    .toLowerCase()) {
  'codex' => const {
    'kind': 'os-sandbox',
    'label': 'OS sandbox',
    'detail':
        'Kernel-enforced workspace-write sandbox (or danger-full-access at Level 4).',
  },
  'claude' => const {
    'kind': 'tool-allowlist',
    'label': 'Tool allowlist',
    'detail':
        'CLI tool allowlist at Levels 0-3; --dangerously-skip-permissions at Level 4.',
  },
  'agy' => const {
    'kind': 'os-sandbox',
    'label': 'OS sandbox',
    'detail':
        'Terminal sandbox with workspace confinement at Levels 0-3; always-proceed at Level 4.',
  },
  'gemini' => const {
    'kind': 'os-sandbox',
    'label': 'OS sandbox',
    'detail':
        'Sandboxed policy modes at Levels 0-3; --approval-mode yolo at Level 4.',
  },
  'copilot' => const {
    'kind': 'tool-allowlist',
    'label': 'Tool allowlist',
    'detail':
        'Tool allow/deny rules (heuristic path checks); --allow-all-tools at Level 4.',
  },
  'opencode' => const {
    'kind': 'tool-allowlist',
    'label': 'Rule broker',
    'detail': 'Ordered permission rules act as a broker, not an OS sandbox.',
  },
  'pi' => const {
    'kind': 'unfenced-host',
    'label': 'Tool list only',
    'detail':
        'No built-in sandbox or approval prompts; enabled tools are its permissions.',
  },
  'goose' => const {
    'kind': 'unfenced-host',
    'label': 'Unfenced host',
    'detail':
        'Developer extension runs with your user rights; pair with a Git worktree.',
  },
  _ => const {
    'kind': 'unfenced-host',
    'label': 'Host rights',
    'detail':
        'Runs with your normal user permissions; use an isolated Git worktree and guardrails.',
  },
};

/// Dual-audience Project Setup Advisor (newcomers + power users, Option B).
Map<String, dynamic> recommendProjectSetup(
  String goalKind, {
  double vramGb = 0,
  double ramGb = 0,
  String gpuName = '',
  List<String> installedAgents = const [],
  List<String> localServers = const [],
  List<String> localAgents = const [],
}) {
  final String hwTier;
  final String hwVerdict;
  final String localTip;
  if (vramGb >= 48 || (vramGb == 0 && ramGb >= 64)) {
    hwTier = 'local_workstation';
    hwVerdict =
        'Workstation-class memory — great for fully local multi-agent teams.';
    localTip =
        'Use llama.cpp (flash attention + q8_0 KV-cache + prompt caching) or Ollama with a 30B–70B+ model for planning and a fast 14B–30B model for edits.';
  } else if (vramGb >= 20) {
    hwTier = 'local_sweet_spot';
    hwVerdict =
        'Sweet spot for local AI — strong enough for fully local coding & writing.';
    localTip =
        'Run a 4-bit 30B-class model (e.g. Qwen-Coder 30B or Devstral Small) on llama.cpp with KV-cache quantization and prompt caching so repeated agent steps stay fast.';
  } else if (vramGb >= 8) {
    hwTier = 'hybrid';
    hwVerdict =
        'Great for hybrid AI — local models for fast work, cloud agents for big plans.';
    localTip =
        'Run a 7B–14B 4-bit model locally via llama.cpp or Ollama (prompt caching on) for quick edits, paired with a cloud agent for architecture and review.';
  } else {
    hwTier = 'cloud_first';
    hwVerdict =
        'Best with cloud agents (or tiny 3B–7B local models for short offline notes).';
    localTip =
        'With under 8 GB VRAM, use a cloud coding agent (Claude, Codex, Antigravity, Gemini) for multi-step projects and keep small local models for quick private Q&A.';
  }

  final serversLower = {for (final s in localServers) s.trim().toLowerCase()};
  final preferredRuntime = serversLower.contains('llamacpp')
      ? 'llama.cpp'
      : serversLower.contains('ollama')
      ? 'Ollama'
      : serversLower.contains('lmstudio')
      ? 'LM Studio'
      : 'llama.cpp or Ollama';

  final chosen = switch (goalKind) {
    'research' => (
      access: 'read-only',
      worktree: false,
      timeout: 20,
      budget: 1.0 as double?,
      escalation: 'ask',
      title: 'Understand & summarize this folder',
      plain:
          'Reads files and answers questions or drafts a plan — changes nothing.',
    ),
    'edit_files' => (
      access: 'project-edit',
      worktree: true,
      timeout: 30,
      budget: 2.0 as double?,
      escalation: 'ask',
      title: 'Edit documents or project files',
      plain:
          'Edits files safely inside your folder (no terminal commands, no internet).',
    ),
    'long_job' => (
      access: 'project-autonomous',
      worktree: true,
      timeout: 180,
      budget: 10.0 as double?,
      escalation: 'auto_in_project',
      title: 'Long independent build or refactor',
      plain:
          'Works independently in an isolated Git copy with time & spend caps (or unlock Level 4 Full Machine Access with explicit confirmation).',
    ),
    'private_local' => (
      access: (hwTier == 'local_sweet_spot' || hwTier == 'local_workstation')
          ? 'project-commands'
          : 'project-edit',
      worktree: true,
      timeout: 60,
      budget: null as double?,
      escalation: 'skip_and_report',
      title: '100% private offline project',
      plain:
          'Stays completely on your PC using $preferredRuntime — nothing is sent to the cloud.',
    ),
    _ => (
      access: 'project-commands',
      worktree: true,
      timeout: 45,
      budget: 4.0 as double?,
      escalation: 'ask',
      title: 'Fix a bug or add a feature',
      plain:
          'Plans, edits in an isolated Git copy, and runs tests before you review & merge.',
    ),
  };

  final agentsLower = [for (final a in installedAgents) a.trim().toLowerCase()];
  final verifiedLocal = [for (final a in localAgents) a.trim().toLowerCase()];
  const cloudOrder = ['claude', 'codex', 'agy', 'gemini', 'copilot'];
  final pool = goalKind == 'private_local'
      ? verifiedLocal
      : [
          for (final a in cloudOrder)
            if (agentsLower.contains(a)) a,
          for (final a in agentsLower)
            if (!cloudOrder.contains(a)) a,
        ];

  final team = <Map<String, String>>[];
  if (pool.isNotEmpty) {
    final builder = pool.first;
    team.add({'agent': builder, 'role': 'lead', 'access': chosen.access});
    if (pool.length > 1 &&
        (goalKind == 'code_feature' || goalKind == 'long_job')) {
      team.add({'agent': pool[1], 'role': 'reviewer', 'access': 'read-only'});
    }
  }

  return {
    'goal_kind': goalKind,
    'recommended_access': chosen.access,
    'use_worktree': chosen.worktree,
    'timeout_minutes': chosen.timeout,
    'budget_usd': chosen.budget,
    'escalation_policy': chosen.escalation,
    'hardware_tier': hwTier,
    'gpu_name': gpuName,
    'vram_gb': double.parse(vramGb.toStringAsFixed(1)),
    'ram_gb': double.parse(ramGb.toStringAsFixed(1)),
    'hardware_verdict': hwVerdict,
    'preferred_runtime': preferredRuntime,
    'local_llm_strategy': localTip,
    'suggested_team': team,
    'plain_what': chosen.plain,
    'title_hint': chosen.title,
  };
}

const needCapability = {
  'edit': 'edit',
  'build': 'shell',
  'test': 'shell',
  'install': 'outside_project',
  'commit': 'git_commit',
  'push': 'git_push',
  'network': 'network',
};

/// The text of the last fenced block named [name] (```name ... ```), or null.
String? lastFencedBlock(String text, String name) {
  final matches = RegExp(
    '^[ \\t]*```[ \\t]*${RegExp.escape(name)}[ \\t]*\\r?\\n([\\s\\S]*?)^[ \\t]*```',
    multiLine: true,
    caseSensitive: false,
  ).allMatches(text);
  return matches.isEmpty ? null : matches.last.group(1);
}

/// The lines of a block: one item per line or comma, list marks removed.
/// "None", "nothing", "n/a" (any case) mean an empty block.
List<String> blockItems(String block, {String separators = '\n'}) => [
  for (final line in block.split(RegExp('[$separators]')))
    if (line.trim().replaceFirst(RegExp(r'^([-*•]|\d+[.)])\s*'), '').trim()
        case final item
        when item.isNotEmpty &&
            !_emptyWords.contains(
              item.toLowerCase().replaceAll(RegExp(r'[().!]'), '').trim(),
            ))
      item,
];

const _emptyWords = {
  'none',
  'nothing',
  'n/a',
  'na',
  '-',
  'all done',
  'nothing left',
};

final _keywords = <String, RegExp>{
  'edit': RegExp(
    r'\b(edit|change|modify|implement|add|fix|write|update|refactor|rename|remove)\b',
  ),
  // Commands and phrases only: "build" and "make" alone are ordinary words
  // ("build a feature", "make it bold") and would ask for shell access.
  'build': RegExp(
    r'\b(compile|cargo build|flutter build|npm run build|make (build|install)|meson|ninja|cmake|makepkg|build (it|the (app|apps|project|package)))\b',
  ),
  'test': RegExp(
    r'\b(cargo test|cargo clippy|clippy|flutter test|npm test|pytest|unittest|test-changed|run (the )?tests?|tests? pass)\b',
  ),
  'install': RegExp(r'\binstall(s|ed|ing)?\b|install\.sh|\bpkexec\b'),
  'commit': RegExp(r'\bcommit(s|ted|ting)?\b'),
  'push': RegExp(r'\bpush(es|ed|ing)?\b'),
  'network': RegExp(r'\b(download|curl|wget|npm install|pip install)\b'),
};

/// What carrying out [plan] needs: the plan's last fenced `needs` block wins
/// (source plan); without one, words of the plan and [brief] (keywords);
/// nothing to read: none.
({List<String> needs, String source}) planNeeds(String plan, String brief) {
  final block = lastFencedBlock(plan, 'needs');
  if (block != null) {
    final named = {
      for (final item in blockItems(block, separators: '\n,'))
        item.toLowerCase(),
    };
    return (
      needs: [
        for (final need in projectNeeds)
          if (named.contains(need)) need,
      ],
      source: 'plan',
    );
  }
  final text = '$plan\n$brief'.toLowerCase();
  if (text.trim().isEmpty) return (needs: const [], source: 'none');
  return (
    needs: [
      for (final need in projectNeeds)
        if (_keywords[need]!.hasMatch(text)) need,
    ],
    source: 'keywords',
  );
}

/// One executing member as the gap check sees it: its agent, the levels its
/// adapter offers and the capabilities per level (feature_routes.dart).
typedef AccessMember = ({
  String agent,
  String level,
  List<String> modes,
  Map<String, Map<String, bool>> capabilities,
});

/// The needs no executing member covers at its level, each with the lowest
/// level that would (`suggest_access`, null when no agent of the team can),
/// the agents that would, and whether only Allow push makes it possible.
List<Map<String, dynamic>> accessGaps(
  List<String> needs,
  List<AccessMember> members,
  bool allowPush,
) {
  bool covers(AccessMember member, String level, String need) =>
      member.capabilities[level]?[needCapability[need]] == true;
  return [
    for (final need in needs)
      if (!members.any((member) => covers(member, member.level, need)))
        (() {
          // The lowest level first; Allow push only when nothing else does.
          for (final (level, push) in [
            ('project-edit', false),
            ('project-commands', allowPush),
            if (!allowPush) ('project-commands', true),
          ]) {
            final able = {
              for (final member in members)
                if (member.modes.contains(level) &&
                    covers(
                      member,
                      push &&
                              member.capabilities.containsKey(
                                'project-commands-push',
                              )
                          ? 'project-commands-push'
                          : level,
                      need,
                    ))
                  member.agent,
            };
            if (able.isNotEmpty) {
              return <String, dynamic>{
                'need': need,
                'members': able.toList(),
                'suggest_access': level,
                'needs_allow_push': push && !allowPush,
              };
            }
          }
          return <String, dynamic>{
            'need': need,
            'members': const <String>[],
            'suggest_access': null,
            'needs_allow_push': false,
          };
        })(),
  ];
}

/// The steps an agent says it left undone: its answer's last fenced
/// `not_done` block, at most [limit] lines of at most 300 characters.
List<String> notDoneItems(String output, {int limit = 20}) {
  final block = lastFencedBlock(output, 'not_done');
  if (block == null) return const [];
  return [
    for (final item in blockItems(block).take(limit))
      item.length > 300 ? '${item.substring(0, 299)}…' : item,
  ];
}

/// How an execution prompt names a level's capabilities.
String capabilityText(Map<String, bool> facts) {
  String yes(String fact) => facts[fact] == true ? 'yes' : 'no';
  return 'edit files: ${yes('edit')}; run commands: ${yes('shell')}; '
      'network: ${yes('network')}; install outside the project: ${yes('outside_project')}; '
      'git commit: ${yes('git_commit')}; git push: ${yes('git_push')}';
}

/// Valid reviewer verdict statuses emitted by reviewers or stored per run.
const reviewVerdictStatuses = {'pass', 'changes_requested', 'blocked'};

/// Parses the last fenced `verdict` block (`pass` | `changes_requested` |
/// `blocked` on line 1, optional short summary on remaining lines).
({String status, String summary})? parseReviewVerdict(String output) {
  final block = lastFencedBlock(output, 'verdict');
  if (block == null) return null;
  final lines = [
    for (final raw in const LineSplitter().convert(block))
      if (raw.trim().isNotEmpty) raw.trim(),
  ];
  if (lines.isEmpty) return null;
  var status = lines.first
      .replaceFirst(RegExp(r'^([-*•]|\d+[.)])\s*'), '')
      .trim()
      .toLowerCase();
  if (status.startsWith('status:')) {
    status = status.substring('status:'.length).trim();
  }
  status = status.split(RegExp(r'\s+')).first;
  if (!reviewVerdictStatuses.contains(status)) return null;
  var summary = lines.skip(1).join(' ').replaceAll(RegExp(r'\s+'), ' ').trim();
  if (summary.length > 500) summary = '${summary.substring(0, 499)}…';
  return (status: status, summary: summary);
}

String _utf8Head(String value, int maxBytes) {
  if (maxBytes <= 0) return '';
  final encoded = utf8.encode(value);
  if (encoded.length <= maxBytes) return value;
  var end = maxBytes;
  while (end > 0 && (encoded[end] & 0xc0) == 0x80) {
    end--;
  }
  return utf8.decode(encoded.sublist(0, end));
}

String _utf8Tail(String value, int maxBytes) {
  if (maxBytes <= 0) return '';
  final encoded = utf8.encode(value);
  if (encoded.length <= maxBytes) return value;
  var start = encoded.length - maxBytes;
  while (start < encoded.length && (encoded[start] & 0xc0) == 0x80) {
    start++;
  }
  return utf8.decode(encoded.sublist(start));
}

/// Builds the bounded handoff text injected into the next assignment prompt,
/// allocating budget fairly across structured member entries so earlier
/// teammates' context is preserved.
String formatHandoffForPrompt(
  String legacyHandoff,
  List<Map<String, dynamic>> entries,
  int maxBytes,
) {
  if (maxBytes <= 0) return '';
  if (entries.isEmpty) return _utf8Tail(legacyHandoff, maxBytes);
  final count = entries.length;
  final baseBudget = max(512, maxBytes ~/ count);
  final headers = <String>[];
  final summaries = <String>[];
  for (final entry in entries) {
    final role = '${entry['role'] ?? 'member'}';
    final agent = '${entry['agent'] ?? 'agent'}';
    final exitCode = entry['exit_code'];
    final verdict = entry['verdict'];
    final header =
        '$role ($agent)${exitCode != null ? ', exit $exitCode' : ''}'
        '${verdict is String && verdict.isNotEmpty ? ' [verdict: $verdict]' : ''}:';
    headers.add(header);
    summaries.add('${entry['summary'] ?? ''}'.trim());
  }
  // Measure unused budget from short entries and redistribute to longer ones.
  var spare = 0;
  final needs = <int>[];
  for (var i = 0; i < count; i++) {
    final headerBytes = utf8.encode(headers[i]).length + 2;
    final bodyBytes = utf8.encode(summaries[i]).length;
    final allowedBody = max(128, baseBudget - headerBytes);
    if (bodyBytes <= allowedBody) {
      spare += allowedBody - bodyBytes;
      needs.add(0);
    } else {
      needs.add(bodyBytes - allowedBody);
    }
  }
  final extraCount = needs.where((n) => n > 0).length;
  final bonus = extraCount > 0 ? spare ~/ extraCount : 0;
  final sections = <String>[];
  for (var i = 0; i < count; i++) {
    final headerBytes = utf8.encode(headers[i]).length + 2;
    final allowedBody =
        max(128, baseBudget - headerBytes) + (needs[i] > 0 ? bonus : 0);
    final raw = summaries[i];
    final body = utf8.encode(raw).length <= allowedBody
        ? raw
        : '${_utf8Head(raw, max(64, allowedBody - 4))}…';
    sections.add('${headers[i]}\n$body');
  }
  final combined = sections.join('\n\n');
  return utf8.encode(combined).length <= maxBytes
      ? combined
      : _utf8Tail(combined, maxBytes);
}
