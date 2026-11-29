import 'dart:async';

import '../persistence/repository.dart';
import 'core_backend.dart';
import 'models.dart';
import 'push.dart';

class ChatState {
  const ChatState({
    this.turns = const [],
    this.pending = const [],
    this.ready = false,
    this.connected = false,
    this.status = '请登录设备',
    this.draft = '',
    this.unread = 0,
    this.review,
  });
  final List<ChatTurn> turns;
  final List<QueuedMessage> pending;
  final bool ready;
  final bool connected;
  final String status;
  final String draft;
  final int unread;
  final ConnectionReview? review;
}

class _SessionStopped implements Exception {}

class BotSession {
  BotSession(
    this.bot,
    this.repository,
    this.backend, {
    DateTime Function()? clock,
    bool autoPoll = true,
    AndroidPush? androidPush,
  }) : clock = clock ?? DateTime.now,
       push = androidPush == null
           ? null
           : BotPush(bot.id, repository, backend, androidPush) {
    loaded = Future.wait<void>([
      _publish('登录后就可以聊天'),
      if (push != null) push!.loaded,
    ]);
    unawaited(_resume().whenComplete(_finishInitialAuthorization));
    if (autoPoll) {
      _timer = Timer.periodic(const Duration(seconds: 2), (_) {
        final interval = state.pending.isEmpty ? 15 : 2;
        if (_active &&
            this.clock().difference(_lastSync).inSeconds >= interval) {
          unawaited(sync());
        }
      });
    }
  }
  final BotProfile bot;
  final ChatRepository repository;
  final ChatBackend backend;
  final BotPush? push;
  final DateTime Function() clock;
  late final Future<void> loaded;
  final _initialAuthorization = Completer<void>();
  void _finishInitialAuthorization() {
    if (!_initialAuthorization.isCompleted) _initialAuthorization.complete();
  }

  ChatState state = const ChatState();
  final _updates = StreamController<ChatState>.broadcast();
  Timer? _timer;
  bool _closed = false;
  bool _active = false;
  bool _connected = false;
  Future<void>? _syncFlight;
  bool _syncIsFull = false;
  int? _syncGeneration;
  int _generation = 0;
  int _publication = 0;
  int _outboxVersion = 0;
  TurnWindow? _turnWindow;
  StreamSubscription<Map<String, dynamic>>? _events;
  Timer? _reconnect;
  Future<void> _eventTail = Future.value();
  int _backoff = 1;

  Future<void> _stopEvents() async {
    _reconnect?.cancel();
    _reconnect = null;
    backend.stopWatching();
    final events = _events;
    _events = null;
    if (events != null) await events.cancel();
  }

  void _startEvents(int generation) {
    if (_closed || !_active || generation != _generation || _events != null) {
      return;
    }
    _events = backend.watchTurns().listen(
      (item) {
        _eventTail = _eventTail
            .then((_) async {
              if (_closed || !_active || generation != _generation) return;
              await repository.merge(bot.id, [item]);
              _guard(generation);
              _backoff = 1;
              _connected = true;
              await _publish('已连接');
            })
            .catchError((Object error) {
              if (error is! _SessionStopped) _streamEnded(generation, error);
            });
      },
      onError: (Object error) => _streamEnded(generation, error),
      onDone: () => _streamEnded(generation, null),
    );
  }

  void _streamEnded(int generation, Object? error) {
    if (_closed || !_active || generation != _generation) return;
    unawaited(_stopEvents());
    _connected = false;
    if (error is BackendError && {401, 403}.contains(error.status)) {
      _generation++;
      _turnWindow = null;
      _active = false;
      unawaited(_withdraw(error).then((_) => _publish('设备授权或登录已失效，请重新登录')));
      return;
    }
    unawaited(_publish('连接中断；正在恢复原任务'));
    _reconnect = Timer(
      Duration(seconds: _backoff),
      () => _startEvents(generation),
    );
    _backoff = (_backoff * 2).clamp(1, 30);
  }

  void _guard(int generation) {
    if (_closed || generation != _generation) throw _SessionStopped();
  }

  DateTime _lastSync = DateTime.fromMillisecondsSinceEpoch(0);
  bool Function() _pushAuthorization() {
    final generation = _generation;
    return () => !_closed && _active && _connected && generation == _generation;
  }

  Future<void> setPushEnabled(bool enabled) async {
    final subscription = push;
    if (subscription == null) throw const BackendError('PUSH_UNAVAILABLE');
    try {
      await subscription.setEnabled(enabled, _pushAuthorization());
    } finally {
      if (!_closed) await _publish(state.status);
    }
  }

  Future<void>? _refreshingPush;
  void refreshPush({bool checkToken = false}) {
    final subscription = push;
    if (subscription == null || !_active || !_connected) return;
    if (!checkToken && _refreshingPush != null) return;
    // An unavailable notification transport must not delay ordinary chat sync.
    final request = subscription
        .refresh(_pushAuthorization(), checkToken: checkToken)
        .catchError((Object _) {});
    _refreshingPush = request;
    unawaited(
      request.whenComplete(() {
        if (identical(_refreshingPush, request)) _refreshingPush = null;
      }),
    );
  }

  Future<void> _withdraw(BackendError error) async {
    push?.sessionChanged();
    if (error.status == 403 && push != null) {
      unawaited(push!.forget().catchError((Object _) {}));
    }
    await repository.withdrawPreviews(bot.id);
  }

  Future<void> _networkTail = Future.value();
  ConnectionReview? _review;
  String? _draft;
  String get draft => _draft ?? state.draft;

  Stream<ChatState> watch() => Stream.multi((sink) {
    final subscription = _updates.stream.listen(
      sink.addSync,
      onDone: sink.closeSync,
    );
    sink.onCancel = subscription.cancel;
    sink.onPause = subscription.pause;
    sink.onResume = subscription.resume;
    sink.add(state);
  });

  Future<void> _publish(String status) async {
    final publication = ++_publication;
    final generation = _generation;
    final window = await repository.readTurnWindow(
      bot.id,
      previous: _active ? _turnWindow : null,
    );
    final pending = await repository.queue(bot.id);
    final viewed = await repository.viewed(bot.id);
    _draft ??= await repository.meta(bot.id, 'draft') as String? ?? '';
    final ready = await backend.canPrepare();
    if (_closed || publication != _publication || generation != _generation) {
      return;
    }
    _turnWindow = _active ? window : null;
    final turns = window.turns;
    state = ChatState(
      turns: turns,
      pending: pending,
      connected: _connected,
      ready: ready,
      status: status,
      draft: _draft!,
      review: _review,
      unread: turns
          .expand((t) => t.replies)
          .where(
            (r) =>
                r.state == 'SENT' &&
                r.text.isNotEmpty &&
                !viewed.contains(r.id),
          )
          .length,
    );
    _updates.add(state);
  }

  Future<void> _network(Future<void> Function() operation) {
    final generation = _generation;
    final next = _networkTail.then((_) async {
      if (_closed || generation != _generation) return;
      try {
        await loaded;
        _guard(generation);
        await operation();
      } on _SessionStopped {
        return;
      } on BackendError catch (error) {
        if (_closed || generation != _generation) return;
        _connected = false;
        if ({401, 403}.contains(error.status)) {
          _generation++;
          _turnWindow = null;
          _active = false;
          await _stopEvents();
          await _withdraw(error);
        }
        await _publish(
          error.code == 'CONNECTION_UNAVAILABLE'
              ? '连接中断；保留原消息，后台会继续尝试同步'
              : '需要处理：${error.code}',
        );
      } catch (_) {
        if (_closed || generation != _generation) return;
        _connected = false;
        await _publish('本地数据或连接暂时不可用，请稍后重试。');
      }
    });
    _networkTail = next;
    return next;
  }

  Future<void> login(String credential) {
    push?.sessionChanged();
    unawaited(_stopEvents());
    final generation = ++_generation;
    _turnWindow = null;
    _active = _connected = false;
    return _network(() async {
      _review = null;
      final result = await backend.login(credential);
      _guard(generation);
      if (result.ready) {
        _active = _connected = true;
        await _syncNow(full: true, generation: generation);
      } else {
        _review = result;
        await _publish('请确认登记此设备');
      }
    });
  }

  Future<void> _resume() => _network(() async {
    final generation = _generation;
    _active = true;
    if (!await backend.resume()) {
      _active = false;
      return;
    }
    _guard(generation);
    _connected = true;
    _finishInitialAuthorization();
    await _publish('已连接，正在同步聊天记录');
    _guard(generation);
    await _syncNow(full: true, generation: generation, deviceVerified: true);
  });

  Future<void> approve() {
    final generation = _generation;
    return _network(() async {
      final review = _review;
      if (review == null) throw const BackendError('请先重新登录以预览设备登记。');
      await backend.approve(review);
      _guard(generation);
      _review = null;
      _active = _connected = true;
      await _syncNow(full: true, generation: generation);
    });
  }

  Future<void> send(
    String text, {
    List<OutgoingImage> images = const [],
    Map<String, dynamic>? moment,
    String? replaceRejected,
  }) async {
    await loaded;
    if ((text.trim().isEmpty && images.isEmpty) || text.runes.length > 20000) {
      throw const BackendError('请输入 1 至 20000 个字符。');
    }
    if (images.length > maxImagesPerMessage) {
      throw const BackendError('一条消息最多带 4 张图片。');
    }
    final packet = await backend.prepare(
      text,
      randomId(),
      clock(),
      images: images,
      moment: moment,
    );
    await repository.enqueue(bot.id, packet, replaceRejected: replaceRejected);
    _outboxVersion++;
    await _publish('消息已在本机入队');
    if (_active) unawaited(sync());
  }

  Future<void> setDraft(String value) {
    _draft = value;
    return repository.setMeta(bot.id, 'draft', value);
  }

  Future<void> markViewed() async {
    await repository.markViewed(
      bot.id,
      state.turns
          .expand((t) => t.replies)
          .where((r) => r.state == 'SENT')
          .map((r) => r.id),
    );
    await _publish(state.status);
  }

  Future<void> discardRejected({String? momentRequestId}) async {
    await repository.discardRejected(bot.id, momentRequestId: momentRequestId);
    await _publish('已移除被拒绝且尚未接受的本地消息');
  }

  Future<void> forgetMoment(String id) async {
    try {
      await backend.forgetMoment(id);
    } on BackendError catch (error) {
      if (error.code != 'MOMENT_NOT_FOUND') rethrow;
    }
    await repository.forgetQueuedMoment(bot.id, id);
    await _publish(state.status);
  }

  Future<void> replyNow(String eventId) {
    final generation = _generation;
    return _network(() async {
      if (!_active) return;
      final item = await backend.replyNow(eventId);
      _guard(generation);
      await repository.merge(bot.id, [item]);
      await _publish(state.status);
    });
  }

  Future<void> sync({bool full = false}) {
    if (!_active || _closed) return Future.value();
    final generation = _generation;
    if (_syncFlight != null &&
        _syncGeneration == generation &&
        (!full || _syncIsFull)) {
      return _syncFlight!;
    }
    // A full sync requested during a recent-page read gets the next network slot.
    _syncIsFull = full;
    _syncGeneration = generation;
    late final Future<void> flight;
    flight = _network(() => _syncNow(full: full, generation: generation))
        .whenComplete(() {
          if (identical(_syncFlight, flight)) _syncFlight = null;
        });
    return _syncFlight = flight;
  }

  Future<void> _drainOutbox(
    int generation, {
    Set<String>? seen,
    bool checkRejectedComments = false,
  }) async {
    for (final message in await repository.queue(bot.id)) {
      _guard(generation);
      if (message.error != null) {
        final target = message.momentTarget;
        if (checkRejectedComments && target != null && target != 'post') {
          // This comment is never resubmitted. Check whether another device
          // forgot its parent while this device was offline.
          try {
            await backend.momentComments(target);
          } on BackendError catch (error) {
            if (error.status == 401 || error.status == 403) rethrow;
            if (error.code == 'MOMENT_NOT_FOUND') {
              _guard(generation);
              await repository.removeQueued(bot.id, message.requestId);
            }
          }
        }
        continue;
      }
      try {
        var eventId = message.eventId;
        if (!message.admitted) {
          final packet = await repository.queuedPacket(
            bot.id,
            message.requestId,
          );
          _guard(generation);
          if (packet == null || packet.error != null) continue;
          eventId = await backend.submit(packet);
          if (message.momentTarget != null) {
            await repository.removeQueued(bot.id, message.requestId);
            continue;
          }
          await repository.accepted(bot.id, message.requestId, eventId);
        }
        _guard(generation);
        if (eventId != null) {
          final items = await backend.status(eventId);
          _guard(generation);
          await repository.merge(bot.id, items);
          seen?.addAll(items.map((item) => item['event_id'] as String));
        }
      } on BackendError catch (error) {
        if (error.code == 'EVENT_ERASED' ||
            (message.imageCount > 0 &&
                error.code == 'NATIVE_IMAGE_NOT_FOUND') ||
            (message.momentTarget != null &&
                error.code == 'MOMENT_NOT_FOUND')) {
          await repository.removeQueued(bot.id, message.requestId);
          continue;
        }
        if (!error.rejected) rethrow;
        await repository.rejected(bot.id, message.requestId, error.code);
      }
    }
  }

  Future<void> _syncNow({
    required bool full,
    required int generation,
    bool deviceVerified = false,
  }) async {
    _guard(generation);
    _lastSync = clock();
    if (!deviceVerified) await backend.refresh();
    _guard(generation);
    var outboxVersion = _outboxVersion;
    await _drainOutbox(generation, checkRejectedComments: full || !_connected);
    _guard(generation);
    final seen = <String>{};
    int? before;
    do {
      _guard(generation);
      final page = await backend.history(before: before);
      _guard(generation);
      final items = (page['items'] as List)
          .map((item) => Map<String, dynamic>.from(item as Map))
          .toList();
      await repository.merge(bot.id, items);
      seen.addAll(items.map((item) => item['event_id'] as String));
      before = page['next_before'] as int?;
      if (full && outboxVersion != _outboxVersion) {
        // Send newly queued messages between pages. They may be newer than
        // the history cursor; keep turns confirmed by their own status read.
        _guard(generation);
        outboxVersion = _outboxVersion;
        await _drainOutbox(generation, seen: seen);
      }
    } while (full && before != null);
    _guard(generation);
    if (full) await repository.reconcile(bot.id, seen);
    _guard(generation);
    if (!_active) return;
    _connected = true;
    await _publish('已连接');
    _startEvents(generation);
    refreshPush();
  }

  Future<void> disconnect() async {
    final generation = ++_generation;
    _turnWindow = null;
    _active = _connected = false;
    await _stopEvents();
    if (_closed || generation != _generation) return;
    _review = null;
    await _publish('正在退出登录，本地消息保留');
    var status = '已退出登录，本地消息保留';
    try {
      await Future.wait<void>([
        backend.logout(),
        if (push != null) push!.prepareLogout(),
      ]);
      if (!_closed && generation == _generation) await push?.forget();
    } on BackendError {
      status = '已退出本机登录；服务器会话注销未确认';
    } catch (_) {
      status = '退出登录未完成，请重试';
    }
    if (!_closed && generation == _generation) await _publish(status);
  }

  Future<void> close() async {
    if (_closed) return;
    _closed = true;
    _turnWindow = null;
    _generation++;
    _timer?.cancel();
    await _stopEvents();
    backend.close();
    // A paused UI subscriber must not block disposal of the other Bot sessions.
    unawaited(_updates.close());
  }
}

class SessionRegistry {
  SessionRegistry(this.repository, this.createBackend, {this.androidPush}) {
    _subscription = repository.watchBots().listen((bots) {
      for (final bot in bots) {
        session(bot);
      }
    });
  }
  final ChatRepository repository;
  final ChatBackend Function(BotProfile) createBackend;
  final AndroidPush? androidPush;
  final Map<String, BotSession> _sessions = {};
  late final StreamSubscription<List<BotProfile>> _subscription;
  Future<void>? _closing;
  BotSession session(BotProfile bot) => _sessions.putIfAbsent(
    bot.id,
    () => BotSession(
      bot,
      repository,
      createBackend(bot),
      androidPush: androidPush,
    ),
  );
  void refreshPushTokens() {
    for (final session in _sessions.values) {
      session.refreshPush(checkToken: true);
    }
  }

  Future<BotSession?> notificationTarget(String route) async {
    if (androidPush == null || !RegExp(r'^[0-9a-f]{32}$').hasMatch(route)) {
      return null;
    }
    for (final bot in await repository.bots()) {
      if (_closing != null) return null;
      final candidate = session(bot);
      await candidate.push!.loaded;
      if (candidate.push!.matches(route)) {
        await candidate._initialAuthorization.future;
        return !candidate._closed &&
                candidate._active &&
                candidate.push!.matches(route)
            ? candidate
            : null;
      }
    }
    return null;
  }

  Future<void> close() => _closing ??= Future.wait<void>([
    // Stop every Bot timer immediately, before waiting for stream cancellation.
    for (final session in _sessions.values) session.close(),
    _subscription.cancel(),
  ]).then((_) {});
}
