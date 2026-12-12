import 'dart:async';

import 'package:flutter/material.dart';

import '../../core/api_client.dart';
import '../../core/api_provider.dart';
import '../../core/app_theme.dart';
import '../../shared/models/models.dart';
import '../result/result_view.dart';

/// Экран прогресса анализа: 4 карточки агентов и опрос статуса запуска.
///
/// Пока запуск в статусах «ожидает» / «в обработке», экран опрашивает
/// `GET /api/v1/runs/{runId}`. По завершении открывает [ResultScreen].
class ProgressScreen extends StatefulWidget {
  const ProgressScreen({
    required this.runId,
    required this.queryText,
    this.analysisType,
    super.key,
  });

  /// Идентификатор запуска.
  final String runId;

  /// Текст исходного запроса для отображения.
  final String queryText;

  /// Сценарий запуска: определяет подпись шага анализа.
  final AnalysisType? analysisType;

  @override
  State<ProgressScreen> createState() => _ProgressScreenState();
}

class _ProgressScreenState extends State<ProgressScreen> {
  ApiClient? _client;
  Run? _run;
  String? _error;
  bool _finished = false;
  bool _cancelled = false;
  Timer? _pollTimer;

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    _client ??= ApiScope.of(context);
    if (_pollTimer == null) {
      _pollTimer = Timer.periodic(const Duration(seconds: 2), (Timer timer) {
        unawaited(_poll());
      });
      unawaited(_poll());
    }
  }

  @override
  void dispose() {
    _stopTimers();
    super.dispose();
  }

  void _stopTimers() {
    _pollTimer?.cancel();
    _pollTimer = null;
  }

  /// Прогресс строится только по фактическим этапам сервера.
  ///
  /// Раньше процент наращивался таймером (+3 % каждые 450 мс до 92 %),
  /// поэтому экран показывал «Validator в процессе» даже когда запуск
  /// стоял в очереди или валидатор уже завершился.
  double get _progress {
    final Run? run = _run;
    if (run == null) {
      return 0;
    }
    if (run.status == RunStatus.completed) {
      return 1;
    }
    final int total = _agentKeys.length;
    if (total == 0) {
      return 0;
    }
    double measured = 0;
    for (final String key in _agentKeys) {
      final _StageState state = _stateForAgent(key);
      if (state == _StageState.completed) {
        measured += 1;
      } else if (state == _StageState.running) {
        measured += _stageProgress(key) ?? 0;
      }
    }
    return (0.02 + 0.96 * measured / total).clamp(0.02, 0.98);
  }

  /// Пока сервер не вернул ни одного этапа, прогресс неопределённый.
  bool get _indeterminate {
    final Run? run = _run;
    if (run == null || _finished) {
      return false;
    }
    if (_isTerminal(run.status)) {
      return false;
    }
    return run.stages.isEmpty;
  }

  bool _isTerminal(RunStatus status) {
    return status == RunStatus.completed ||
        status == RunStatus.validationFailed ||
        status == RunStatus.error ||
        status == RunStatus.noData ||
        status == RunStatus.cancelled;
  }

  /// Понятная подпись состояния вместо фиксированного «выполняется…».
  String get _statusLabel {
    final Run? run = _run;
    if (run == null) {
      return 'получение состояния…';
    }
    switch (run.status) {
      case RunStatus.waiting:
        final int? position = run.queuePosition;
        return position == null ? 'в очереди' : 'в очереди: позиция $position';
      case RunStatus.processing:
        if (run.attemptCount > 0) {
          return 'повторная попытка ${run.attemptCount + 1}';
        }
        return 'выполняется…';
      case RunStatus.completed:
        return 'завершено';
      case RunStatus.validationFailed:
        return 'результат отклонён проверкой';
      case RunStatus.noData:
        return 'данные недоступны';
      case RunStatus.error:
        return 'ошибка';
      case RunStatus.cancelled:
        return 'отменено';
      case RunStatus.unknown:
        return 'неизвестный статус';
    }
  }

  Future<void> _poll() async {
    final ApiClient? client = _client;
    if (client == null || _finished) {
      return;
    }
    try {
      final Run run = await client.getRun(widget.runId);
      if (!mounted) {
        return;
      }
      setState(() {
        _run = run;
      });
      if (run.status == RunStatus.completed ||
          run.status == RunStatus.validationFailed) {
        await _openResult();
      } else if (run.status == RunStatus.error ||
          run.status == RunStatus.noData ||
          run.status == RunStatus.cancelled) {
        _stopTimers();
        setState(() {
          _cancelled = run.status == RunStatus.cancelled;
          _error = run.statusReason ??
              (_cancelled ? 'Анализ отменён пользователем' : 'Не удалось выполнить анализ');
        });
      }
    } on ApiException catch (error) {
      if (!mounted) {
        return;
      }
      setState(() {
        _error = error.message;
      });
    }
  }

  Future<void> _openResult() async {
    if (_finished) {
      return;
    }
    _finished = true;
    _stopTimers();
    await Future<void>.delayed(const Duration(milliseconds: 500));
    if (!mounted) {
      return;
    }
    final NavigatorState navigator = Navigator.of(context);
    await navigator.pushReplacement(
      MaterialPageRoute<void>(
        builder: (_) => ResultScreen(runId: widget.runId),
      ),
    );
  }

  Future<void> _cancel() async {
    final ApiClient? client = _client;
    if (client == null || _cancelled || _finished) {
      _backToQuery();
      return;
    }
    _stopTimers();
    try {
      await client.cancelRun(widget.runId);
      if (!mounted) {
        return;
      }
      setState(() {
        _cancelled = true;
        _error = 'Анализ отменён пользователем';
      });
    } on ApiException catch (error) {
      if (!mounted) {
        return;
      }
      setState(() {
        _error = error.message;
      });
    }
  }

  void _backToQuery() {
    _stopTimers();
    Navigator.of(context).pop();
  }

  /// Ключи агентов в порядке отображения (поле `agent` этапа RunStage).
  List<String> get _agentKeys {
    final int total = _agentsFor(widget.analysisType).length;
    return _allAgentKeys.take(total).toList(growable: false);
  }

  /// Последний фактический этап агента (при повторной попытке — новый).
  RunStage? _lastStage(String key) {
    RunStage? last;
    for (final RunStage stage in _run?.stages ?? const <RunStage>[]) {
      if (stage.agent == key) {
        last = stage;
      }
    }
    return last;
  }

  /// Состояние агента по последнему фактическому этапу из API.
  _StageState _stateForAgent(String key) {
    final RunStage? stage = _lastStage(key);
    if (stage == null) {
      return _StageState.waiting;
    }
    switch (stage.status) {
      case 'completed':
      case 'skipped':
        return _StageState.completed;
      case 'failed':
        return _StageState.failed;
      case 'running':
        return _StageState.running;
      default:
        return _StageState.waiting;
    }
  }

  /// Измеримый прогресс подэтапа; `null` — индикатор неопределённый.
  double? _stageProgress(String key) {
    final RunStage? stage = _lastStage(key);
    if (stage == null) {
      return 0;
    }
    if (stage.status == 'completed' || stage.status == 'skipped') {
      return 1;
    }
    if (stage.status == 'failed') {
      return 0;
    }
    final Object? value = stage.details['progress'];
    if (value is num) {
      return value.toDouble().clamp(0.0, 1.0);
    }
    return null;
  }

  _StageState _stageState(int index) {
    final List<String> keys = _agentKeys;
    if (index < 0 || index >= keys.length) {
      return _StageState.waiting;
    }
    return _stateForAgent(keys[index]);
  }

  String _stageLog(int index, _StageState state) {
    final List<String> keys = _agentKeys;
    final RunStage? stage =
        index >= 0 && index < keys.length ? _lastStage(keys[index]) : null;
    final Object? operation = stage?.details['operation'];
    switch (state) {
      case _StageState.completed:
        return 'Этап завершён';
      case _StageState.running:
        return operation is String && operation.isNotEmpty
            ? operation
            : 'Агент обрабатывает данные…';
      case _StageState.failed:
        final Object? error = stage?.details['error'];
        return error is String && error.isNotEmpty
            ? 'Этап прерван: $error'
            : 'Этап прерван';
      case _StageState.waiting:
        if (_run?.status == RunStatus.waiting) {
          final int? position = _run?.queuePosition;
          return position == null
              ? 'Запуск в очереди'
              : 'Запуск в очереди: позиция $position';
        }
        return 'Ожидание предыдущего агента';
    }
  }

  @override
  Widget build(BuildContext context) {
    final TextTheme textTheme = Theme.of(context).textTheme;
    final bool failed = _error != null;
    return Scaffold(
      appBar: AppBar(title: const Text('Анализ территории')),
      body: SafeArea(
        child: SingleChildScrollView(
          padding: const EdgeInsets.all(24),
          child: Center(
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 1100),
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.stretch,
                children: <Widget>[
                  _buildQueryCard(),
                  const SizedBox(height: 24),
                  Row(
                    mainAxisAlignment: MainAxisAlignment.spaceBetween,
                    children: <Widget>[
                      Text(
                        'Анализ территории',
                        style: textTheme.titleMedium?.copyWith(
                          fontWeight: FontWeight.w700,
                          color: AppColors.text,
                        ),
                      ),
                      Text(
                        _indeterminate
                            ? _statusLabel
                            : '${(_progress * 100).round()}% · $_statusLabel',
                        style: const TextStyle(
                          color: AppColors.primary,
                          fontWeight: FontWeight.w700,
                          fontSize: 16,
                        ),
                      ),
                    ],
                  ),
                  const SizedBox(height: 10),
                  ClipRRect(
                    borderRadius: BorderRadius.circular(6),
                    child: LinearProgressIndicator(
                      value: _indeterminate ? null : _progress,
                      minHeight: 8,
                      backgroundColor: AppColors.border,
                      color: AppColors.primary,
                    ),
                  ),
                  const SizedBox(height: 8),
                  Text(
                    _run?.attemptCount != null && (_run?.attemptCount ?? 0) > 0
                        ? 'Агенты последовательно обрабатывают данные; '
                            'выполняется повторная попытка после сбоя'
                        : 'Агенты последовательно обрабатывают данные',
                    style: const TextStyle(color: AppColors.muted, fontSize: 13),
                  ),
                  const SizedBox(height: 20),
                  if (failed) _buildError() else _buildAgents(),
                  const SizedBox(height: 28),
                  Center(
                    child: TextButton(
                      onPressed: _cancelled
                          ? _backToQuery
                          : () => unawaited(_cancel()),
                      child: Text(
                        _cancelled
                            ? 'Вернуться к запросу'
                            : 'Отменить и вернуться к запросу',
                      ),
                    ),
                  ),
                ],
              ),
            ),
          ),
        ),
      ),
    );
  }

  Widget _buildQueryCard() {
    return Container(
      padding: const EdgeInsets.all(20),
      decoration: BoxDecoration(
        color: AppColors.surface,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(color: AppColors.border),
      ),
      child: Row(
        children: <Widget>[
          const Icon(Icons.auto_awesome, color: AppColors.primary),
          const SizedBox(width: 12),
          Expanded(
            child: Text(
              widget.queryText,
              style: const TextStyle(fontSize: 16, color: AppColors.text),
            ),
          ),
        ],
      ),
    );
  }

  Widget _buildAgents() {
    final List<_AgentSpec> agents = _agentsFor(widget.analysisType);
    return LayoutBuilder(
      builder: (BuildContext context, BoxConstraints constraints) {
        final bool narrow = constraints.maxWidth < 760;
        final double cardWidth = narrow
            ? constraints.maxWidth
            : (constraints.maxWidth - 48) / 4;
        return Wrap(
          spacing: 16,
          runSpacing: 16,
          children: List<Widget>.generate(agents.length, (int index) {
            final _StageState state = _stageState(index);
            final List<String> keys = _agentKeys;
            final double? stageProgress =
                index < keys.length ? _stageProgress(keys[index]) : 0;
            return SizedBox(
              width: cardWidth,
              child: _AgentCard(
                spec: agents[index],
                state: state,
                logText: _stageLog(index, state),
                progress: stageProgress,
              ),
            );
          }),
        );
      },
    );
  }

  Widget _buildError() {
    return Container(
      padding: const EdgeInsets.all(20),
      decoration: BoxDecoration(
        color: AppColors.errorBg,
        borderRadius: BorderRadius.circular(16),
      ),
      child: Row(
        children: <Widget>[
          Icon(
            _cancelled ? Icons.cancel_outlined : Icons.error_outline,
            color: AppColors.errorText,
          ),
          const SizedBox(width: 12),
          Expanded(
            child: Text(
              _error ?? 'Не удалось выполнить анализ',
              style: const TextStyle(color: AppColors.errorText),
            ),
          ),
        ],
      ),
    );
  }
}

enum _StageState { waiting, running, completed, failed }

/// Порядок агентов совпадает с порядком карточек и полем `agent` в RunStage.
const List<String> _allAgentKeys = <String>[
  'researcher',
  'analyst',
  'visualizer',
  'validator',
];

class _AgentSpec {
  const _AgentSpec({
    required this.icon,
    required this.name,
    required this.role,
  });

  final IconData icon;
  final String name;
  final String role;
}

const List<_AgentSpec> _agents = <_AgentSpec>[
  _AgentSpec(
    icon: Icons.manage_search,
    name: 'Researcher',
    role: 'Поиск данных',
  ),
  _AgentSpec(
    icon: Icons.insights,
    name: 'Analyst',
    role: 'Анализ спутниковых данных',
  ),
  _AgentSpec(
    icon: Icons.layers_outlined,
    name: 'Visualizer',
    role: 'Построение карты',
  ),
  _AgentSpec(
    icon: Icons.check_circle_outline,
    name: 'Validator',
    role: 'Проверка результата',
  ),
];

/// Подпись шага анализа по сценарию: шаг не должен называться NDVI в
/// запуске про застройку или затопление.
String _analystRole(AnalysisType? analysisType) {
  switch (analysisType) {
    case AnalysisType.flood:
      return 'Анализ воды (MNDWI)';
    case AnalysisType.builtUp:
      return 'Анализ застройки (NDBI)';
    case AnalysisType.vegetation:
    case null:
      return 'Анализ NDVI';
  }
}

List<_AgentSpec> _agentsFor(AnalysisType? analysisType) {
  return <_AgentSpec>[
    for (final _AgentSpec spec in _agents)
      spec.name == 'Analyst'
          ? _AgentSpec(
              icon: spec.icon,
              name: spec.name,
              role: _analystRole(analysisType),
            )
          : spec,
  ];
}

class _AgentCard extends StatelessWidget {
  const _AgentCard({
    required this.spec,
    required this.state,
    required this.logText,
    required this.progress,
  });

  final _AgentSpec spec;
  final _StageState state;
  final String logText;
  final double? progress;

  Color get _badgeBackground {
    switch (state) {
      case _StageState.waiting:
        return const Color(0xFFF1F5F9);
      case _StageState.running:
        return const Color(0xFFDBEAFE);
      case _StageState.completed:
        return AppColors.successBg;
      case _StageState.failed:
        return AppColors.errorBg;
    }
  }

  Color get _badgeForeground {
    switch (state) {
      case _StageState.waiting:
        return AppColors.muted;
      case _StageState.running:
        return AppColors.primary;
      case _StageState.completed:
        return AppColors.successText;
      case _StageState.failed:
        return AppColors.errorText;
    }
  }

  Color get _progressColor {
    switch (state) {
      case _StageState.waiting:
        return AppColors.border;
      case _StageState.running:
        return AppColors.primary;
      case _StageState.completed:
        return AppColors.retained;
      case _StageState.failed:
        return AppColors.lost;
    }
  }

  String get _badgeLabel {
    switch (state) {
      case _StageState.waiting:
        return 'Ожидает';
      case _StageState.running:
        return 'В процессе';
      case _StageState.completed:
        return 'Завершено';
      case _StageState.failed:
        return 'Ошибка';
    }
  }

  @override
  Widget build(BuildContext context) {
    final bool highlighted = state == _StageState.running;
    return Container(
      padding: const EdgeInsets.all(18),
      decoration: BoxDecoration(
        color: AppColors.surface,
        borderRadius: BorderRadius.circular(16),
        border: Border.all(
          color: highlighted ? AppColors.primary : AppColors.border,
          width: highlighted ? 1.5 : 1,
        ),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: <Widget>[
          Row(
            children: <Widget>[
              Container(
                width: 40,
                height: 40,
                decoration: BoxDecoration(
                  color: highlighted ? AppColors.accentSoft : const Color(0xFFF1F5F9),
                  borderRadius: BorderRadius.circular(12),
                ),
                child: Icon(
                  spec.icon,
                  color: highlighted ? AppColors.primary : AppColors.muted,
                  size: 20,
                ),
              ),
              const Spacer(),
              Container(
                padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 4),
                decoration: BoxDecoration(
                  color: _badgeBackground,
                  borderRadius: BorderRadius.circular(20),
                ),
                child: Text(
                  _badgeLabel,
                  style: TextStyle(
                    fontSize: 11,
                    fontWeight: FontWeight.w600,
                    color: _badgeForeground,
                  ),
                ),
              ),
            ],
          ),
          const SizedBox(height: 16),
          Text(
            spec.name,
            style: const TextStyle(
              fontSize: 16,
              fontWeight: FontWeight.w700,
              color: AppColors.text,
            ),
          ),
          const SizedBox(height: 4),
          Text(
            spec.role,
            style: const TextStyle(fontSize: 13, color: AppColors.muted),
          ),
          const SizedBox(height: 16),
          Text(
            logText,
            style: const TextStyle(fontSize: 12, color: AppColors.muted),
          ),
          const SizedBox(height: 12),
          ClipRRect(
            borderRadius: BorderRadius.circular(4),
            child: LinearProgressIndicator(
              value: progress,
              minHeight: 6,
              backgroundColor: AppColors.border,
              color: _progressColor,
            ),
          ),
        ],
      ),
    );
  }
}
