import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:path/path.dart' as p;

import '../protocol.dart';

/// Maximum bytes accepted for one JSON-RPC line on stdin (fits a 48 KiB plan
/// plus brief, team and metadata with headroom).
const projectsMcpMaxLine = 256 * 1024;

const _int64Max = 0x7fffffffffffffff;
const _int64Min = -0x8000000000000000;
const _activeStatuses = {'planning', 'running', 'reviewing', 'pausing'};
const _maxWaitSeconds = 300;
const _defaultWaitSeconds = 30;

const _readOnlyTools = {
  'projects_profiles',
  'projects_summary',
  'projects_list',
  'projects_get',
  'projects_diff',
  'projects_logs',
  'projects_wait',
};

typedef ProjectsMcpCall =
    Future<Map<String, dynamic>> Function(
      String operation,
      Map<String, dynamic> params, {
      bool refresh,
    });

/// Cancellation token for long-running MCP calls such as `projects_wait`.
final class ProjectsMcpCancel {
  final _completer = Completer<void>();

  bool get isCancelled => _completer.isCompleted;
  Future<void> get onCancel => _completer.future;

  void cancel() {
    if (!_completer.isCompleted) _completer.complete();
  }
}

/// Tool definitions exposed by `maprisma-core projects-mcp`.
const List<Map<String, Object?>> projectsMcpTools = [
  {
    'name': 'projects_profiles',
    'description':
        'List detected coding agent profiles (with access modes, capabilities, and permissions) and local runtimes.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'refresh': {
          'type': 'boolean',
          'description':
              'Force a fresh scan of installed agents and local runtimes.',
        },
      },
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_summary',
    'description':
        'Return board counts (running, pausing, waiting, attention, needs_you, ready, drafts, finished, total, by_agent).',
    'inputSchema': {
      'type': 'object',
      'properties': <String, Object?>{},
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_list',
    'description':
        'List all projects on the board with status, issues, access gaps, partial status, and summary.',
    'inputSchema': {
      'type': 'object',
      'properties': <String, Object?>{},
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_get',
    'description':
        'Get the full view of one project (goal, plan, team, events, handoff, needs, access_gaps, effective_capabilities, not_done, partial, revision).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_save',
    'description':
        'Create a project (omit id) or update an existing project (pass id and revision).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
        'title': {'type': 'string'},
        'brief': {'type': 'string'},
        'path': {'type': 'string'},
        'team': {'type': 'array'},
        'plan_team': {
          'type': ['array', 'null'],
        },
        'setup_requests': {'type': 'object'},
        'plan': {'type': 'string'},
        'allow_push': {'type': 'boolean'},
        'timeout_minutes': {
          'type': ['integer', 'null'],
        },
        'max_budget_usd': {
          'type': ['number', 'null'],
          'description':
              'Optional per-assignment USD limit passed only to agents with native budget flags (e.g. Claude).',
        },
        'require_acceptance': {'type': 'boolean'},
        'use_worktree': {'type': 'boolean'},
      },
      'required': ['title', 'brief', 'path', 'team'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_move',
    'description':
        'Move a project before another project id on the board (omit before or pass null to move to the end).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'before': {
          'type': ['string', 'null'],
        },
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_set_importance',
    'description': 'Set a project importance mark (high, medium, or low).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'importance': {
          'type': 'string',
          'enum': ['high', 'medium', 'low'],
        },
      },
      'required': ['id', 'importance'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_set_schedule',
    'description':
        'Set a recurring run schedule object for a project, or pass null to clear it.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'schedule': {
          'type': ['object', 'null'],
        },
      },
      'required': ['id', 'schedule'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_delete',
    'description':
        'Delete a project record from the store (leaves the project folder on disk untouched).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_review',
    'description':
        'Approve or unapprove a project plan. Set accept_gaps: true to approve with access gaps left to the user.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
        'approved': {'type': 'boolean'},
        'accept_gaps': {'type': 'boolean'},
      },
      'required': ['id', 'revision', 'approved'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_setup',
    'description':
        'Ask a helper agent to draft a team setup proposal (no filesystem tools, no execution).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
        'request': {'type': 'string'},
        'agent': {'type': 'string'},
        'target': {
          'type': 'string',
          'enum': ['plan', 'run'],
        },
      },
      'required': ['id', 'revision', 'request'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_setup_apply',
    'description':
        'Apply the latest reviewed team setup proposal to the project.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_plan',
    'description': 'Start read-only planning with the project planning team.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_run',
    'description':
        'Run the approved plan with the project execution team in the project folder.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_continue',
    'description': 'Continue a paused or interrupted project from its handoff.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
        'acknowledge_interrupted': {'type': 'boolean'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_pause',
    'description':
        'Pause a running project and wait for its supervised agent processes to stop.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'run_id': {'type': 'string'},
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_message',
    'description':
        'Send a message to a running project (mode: queue waits for next assignment; now pauses and continues).',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'run_id': {'type': 'string'},
        'text': {'type': 'string'},
        'mode': {
          'type': 'string',
          'enum': ['queue', 'now'],
        },
        'acknowledge_interrupted': {'type': 'boolean'},
      },
      'required': ['id', 'run_id', 'text'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_message_drop',
    'description': 'Remove a queued (undelivered) message from a project.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'message_id': {'type': 'string'},
      },
      'required': ['id', 'message_id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_wait',
    'description':
        'Wait until a project leaves active states (planning, running, reviewing, pausing) or timeout_seconds elapses.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'timeout_seconds': {
          'type': 'number',
          'description':
              'Maximum seconds to wait (greater than 0, up to 300; default 30).',
        },
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_diff',
    'description':
        'Inspect git branch, changed files, commits since base, and bounded unified diff for a project.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_logs',
    'description':
        'List saved per-assignment execution logs for a project, or read one log file by name.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'file': {'type': 'string'},
      },
      'required': ['id'],
      'additionalProperties': false,
    },
  },
  {
    'name': 'projects_rework',
    'description':
        'Send reviewer findings or feedback back to the execution team and start a rework run.',
    'inputSchema': {
      'type': 'object',
      'properties': {
        'id': {'type': 'string'},
        'revision': {'type': 'integer'},
        'feedback': {'type': 'string'},
      },
      'required': ['id', 'revision'],
      'additionalProperties': false,
    },
  },
];

const _directOperations = {
  'projects_summary': 'summary',
  'projects_list': 'list',
  'projects_get': 'get',
  'projects_save': 'save',
  'projects_move': 'move',
  'projects_set_importance': 'set_importance',
  'projects_set_schedule': 'set_schedule',
  'projects_delete': 'delete',
  'projects_review': 'review',
  'projects_setup': 'setup',
  'projects_setup_apply': 'setup_apply',
  'projects_plan': 'plan',
  'projects_run': 'run',
  'projects_continue': 'continue',
  'projects_pause': 'pause',
  'projects_message': 'message',
  'projects_message_drop': 'message_drop',
  'projects_diff': 'git_diff',
  'projects_logs': 'logs',
  'projects_rework': 'rework',
};

final Map<String, Set<String>> _allowedKeysByTool = {
  for (final tool in projectsMcpTools)
    tool['name']! as String: {
      for (final key
          in ((tool['inputSchema']! as Map)['properties']! as Map).keys)
        key as String,
    },
};

/// Parse `projects-mcp [--data-dir <path>]` CLI arguments.
/// Returns the normalized data directory path or null for the default store.
String? parseProjectsMcpArgs(List<String> args) {
  if (args.isEmpty || args.first != 'projects-mcp') {
    throw const FormatException('Expected projects-mcp');
  }
  String? dataDir;
  for (var i = 1; i < args.length; i++) {
    final arg = args[i];
    String raw;
    if (arg == '--data-dir') {
      if (dataDir != null || i + 1 >= args.length) {
        throw const FormatException('Missing or duplicate --data-dir');
      }
      raw = args[++i];
    } else if (arg.startsWith('--data-dir=')) {
      if (dataDir != null) {
        throw const FormatException('Duplicate --data-dir');
      }
      raw = arg.substring('--data-dir='.length);
    } else {
      throw FormatException('Unknown option: $arg');
    }
    if (raw.trim().isEmpty || raw.contains('\x00')) {
      throw const FormatException('Invalid --data-dir path');
    }
    dataDir = p.normalize(p.absolute(raw));
  }
  return dataDir;
}

bool _validId(Object? id) =>
    (id is int && id >= _int64Min && id <= _int64Max) ||
    (id is String && id.length <= 256);

bool _isNestedManaged(Map<String, String> environment) =>
    environment.containsKey('MAPRISMA_PROJECT_MANAGED') ||
    environment.containsKey('AI_AGENTS_MAP_PROJECT_MANAGED');

Map<String, Object?> _toolText(
  Map<String, dynamic> payload, {
  bool error = false,
}) => {
  'content': [
    {'type': 'text', 'text': jsonEncode(payload)},
  ],
  'isError': error,
};

bool _isSettled(Map<String, dynamic> project) =>
    !_activeStatuses.contains(project['status']) &&
    project['processes_stopping'] != true;

/// Handle one JSON-RPC 2.0 frame for the Maprisma Projects MCP server.
/// Returns null for valid JSON-RPC notifications (frames with string `method`
/// and no `id`).
Future<Map<String, Object?>?> projectsMcpReply(
  dynamic frame,
  ProjectsMcpCall call, {
  String serverName = 'Maprisma Projects',
  Duration pollInterval = const Duration(milliseconds: 200),
  ProjectsMcpCancel? cancelToken,
  Map<String, String>? environment,
}) async {
  if (frame is! Map || frame['jsonrpc'] != '2.0') {
    return {
      'jsonrpc': '2.0',
      'id': null,
      'error': {'code': -32600, 'message': 'Invalid request'},
    };
  }
  final method = frame['method'];
  if (method is! String || method.isEmpty) {
    return {
      'jsonrpc': '2.0',
      'id': _validId(frame['id']) ? frame['id'] : null,
      'error': {'code': -32600, 'message': 'Invalid request'},
    };
  }
  if (!frame.containsKey('id')) return null;
  final id = frame['id'];
  if (!_validId(id)) {
    return {
      'jsonrpc': '2.0',
      'id': null,
      'error': {'code': -32600, 'message': 'Invalid request'},
    };
  }
  final reply = <String, Object?>{'jsonrpc': '2.0', 'id': id};
  final params = frame['params'];
  switch (method) {
    case 'initialize':
      reply['result'] = {
        'protocolVersion': '2024-11-05',
        'capabilities': {'tools': <String, Object?>{}},
        'serverInfo': {'name': serverName, 'version': '1'},
      };
    case 'ping':
      reply['result'] = <String, Object?>{};
    case 'tools/list':
      reply['result'] = {'tools': projectsMcpTools};
    case 'tools/call':
      if (params is! Map) {
        reply['error'] = {'code': -32602, 'message': 'Invalid tool call'};
        break;
      }
      final name = params['name'];
      final rawArgs = params['arguments'] ?? <String, dynamic>{};
      if (name is! String ||
          rawArgs is! Map ||
          rawArgs.keys.any((k) => k is! String)) {
        reply['error'] = {'code': -32602, 'message': 'Invalid tool call'};
        break;
      }
      final allowed = _allowedKeysByTool[name];
      if (allowed == null) {
        reply['error'] = {'code': -32602, 'message': 'Invalid tool call'};
        break;
      }
      final arguments = Map<String, dynamic>.from(rawArgs);
      final unknown = arguments.keys.where((k) => !allowed.contains(k));
      if (unknown.isNotEmpty) {
        reply['result'] = _toolText({
          'code': 'invalid_request',
          'message': 'Unexpected parameter: ${unknown.first}',
        }, error: true);
        break;
      }
      if (!_readOnlyTools.contains(name) &&
          _isNestedManaged(environment ?? Platform.environment)) {
        reply['result'] = _toolText({
          'code': 'project_nested_mcp_refused',
          'message':
              'Mutating or launching projects over MCP is refused from inside a managed project run.',
        }, error: true);
        break;
      }
      if (name == 'projects_profiles') {
        if (arguments.containsKey('refresh') && arguments['refresh'] is! bool) {
          reply['result'] = _toolText({
            'code': 'invalid_request',
            'message': 'refresh must be a boolean',
          }, error: true);
          break;
        }
        final refresh = arguments['refresh'] == true;
        reply['result'] = await _runTool(
          () => call('profiles', const {}, refresh: refresh),
        );
      } else if (name == 'projects_wait') {
        reply['result'] = await _runWait(
          arguments,
          call,
          pollInterval,
          cancelToken,
        );
      } else {
        final op = _directOperations[name]!;
        reply['result'] = await _runTool(() => call(op, arguments));
      }
    default:
      reply['error'] = {'code': -32601, 'message': 'Method not found'};
  }
  return reply;
}

Future<Map<String, Object?>> _runTool(
  Future<Map<String, dynamic>> Function() action,
) async {
  try {
    return _toolText(await action());
  } on FormatException catch (error) {
    return _toolText({
      'code': 'invalid_request',
      if (error.message.isNotEmpty) 'message': error.message,
    }, error: true);
  } on ServiceError catch (error) {
    return _toolText({
      'code': error.code,
      if (error.code == 'project_center_busy')
        'message':
            'Another Maprisma process holds the project store lock. Close it and retry.',
    }, error: true);
  }
}

Future<Map<String, Object?>> _runWait(
  Map<String, dynamic> arguments,
  ProjectsMcpCall call,
  Duration pollInterval,
  ProjectsMcpCancel? cancelToken,
) async {
  final projectId = arguments['id'];
  if (projectId is! String || projectId.trim().isEmpty) {
    return _toolText({
      'code': 'invalid_request',
      'message': 'id must be a non-empty string',
    }, error: true);
  }
  final rawTimeout = arguments['timeout_seconds'];
  final double timeoutSeconds;
  if (rawTimeout == null) {
    timeoutSeconds = _defaultWaitSeconds.toDouble();
  } else if (rawTimeout is num &&
      rawTimeout.isFinite &&
      rawTimeout > 0 &&
      rawTimeout <= _maxWaitSeconds) {
    timeoutSeconds = rawTimeout.toDouble();
  } else {
    return _toolText({
      'code': 'invalid_request',
      'message':
          'timeout_seconds must be greater than 0 and at most $_maxWaitSeconds',
    }, error: true);
  }
  return _runTool(() async {
    final deadline = DateTime.now().add(
      Duration(milliseconds: (timeoutSeconds * 1000).round()),
    );
    while (true) {
      final result = await call('get', {'id': projectId});
      final project = result['project'];
      if (project is Map<String, dynamic> && _isSettled(project)) {
        return {'project': project, 'settled': true};
      }
      if (cancelToken?.isCancelled == true) {
        return {'project': project, 'settled': false, 'cancelled': true};
      }
      final remaining = deadline.difference(DateTime.now());
      if (remaining <= Duration.zero) {
        return {'project': project, 'settled': false};
      }
      final delay = remaining < pollInterval ? remaining : pollInterval;
      if (cancelToken == null) {
        await Future<void>.delayed(delay);
      } else {
        await Future.any<void>([
          Future<void>.delayed(delay),
          cancelToken.onCancel,
        ]);
      }
      if (cancelToken?.isCancelled == true) {
        final latest = await call('get', {'id': projectId});
        return {
          'project': latest['project'],
          'settled': false,
          'cancelled': true,
        };
      }
    }
  });
}
