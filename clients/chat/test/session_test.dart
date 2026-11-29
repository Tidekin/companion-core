import 'dart:async';
import 'dart:typed_data';

import 'package:drift/native.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:companion_chat/chat/core_backend.dart';
import 'package:companion_chat/chat/models.dart';
import 'package:companion_chat/chat/session.dart';
import 'package:companion_chat/persistence/database.dart';
import 'package:companion_chat/persistence/repository.dart';
import 'package:companion_chat/persistence/vault.dart';
import 'package:companion_chat/dev/demo_backend.dart';

class PagedResume extends DemoBackend {
  PagedResume(super.bot);
  final authorization = Completer<void>();
  final firstPage = Completer<void>();
  final lastPage = Completer<void>();
  final reachedLastPage = Completer<void>();
  @override
  Future<bool> resume() async {
    await authorization.future;
    return true;
  }

  @override
  Future<Map<String, dynamic>> history({int? before}) async {
    if (before == null) {
      await firstPage.future;
      return {'items': [], 'next_before': 1};
    }
    if (!reachedLastPage.isCompleted) reachedLastPage.complete();
    await lastPage.future;
    return {'items': [], 'next_before': null};
  }
}

class SizeLimitedBackend extends DemoBackend {
  SizeLimitedBackend(super.bot);
  int rejectedUploads = 0;
  BackendError uploadError = const BackendError(
    'NATIVE_IMAGE_TOO_LARGE',
    status: 413,
  );

  @override
  Future<String> submit(PendingMessage message) {
    if (message.images.isNotEmpty) {
      rejectedUploads++;
      throw uploadError;
    }
    return super.submit(message);
  }
}

class PausedRecentPage extends DemoBackend {
  PausedRecentPage(super.bot);
  bool pause = false;
  final reached = Completer<void>();
  final release = Completer<void>();
  final pages = <int?>[];

  @override
  Future<Map<String, dynamic>> history({int? before}) async {
    if (!pause) return super.history(before: before);
    pages.add(before);
    if (!reached.isCompleted) {
      reached.complete();
      await release.future;
    }
    return {'items': [], 'next_before': before == null ? 1 : null};
  }
}

class RejectedComments extends DemoBackend {
  RejectedComments(super.bot);
  final errors = <String, BackendError>{};
  @override
  Future<String> submit(PendingMessage message) async =>
      throw const BackendError('OWNER_AUTHORITY_STALE', status: 403);
  @override
  Future<MomentCommentPage> momentComments(String momentId, {String? before}) {
    final error = errors[momentId];
    if (error != null) throw error;
    return super.momentComments(momentId, before: before);
  }
}

void main() {
  late ChatDatabase db;
  late ChatRepository repo;
  Future<BotSession> create(String id, DemoBackend backend) async {
    await repo.addBot(backend.bot);
    final session = BotSession(backend.bot, repo, backend, autoPoll: false);
    await session.loaded;
    addTearDown(session.close);
    return session;
  }

  BotProfile bot(String id) =>
      BotProfile(id: id, name: id, endpoint: Uri.parse('https://$id.test'));
  setUp(() {
    db = ChatDatabase(NativeDatabase.memory());
    repo = ChatRepository(db, CacheCipher(MemoryVault()));
  });
  tearDown(() => db.close());

  test('after reconnect only a confirmed missing parent clears its rejected comment', () async {
    final backend = RejectedComments(bot('a'));
    final session = await create('a', backend);
    for (final target in ['gone', 'offline', 'present']) {
      await session.send(
        'local $target',
        moment: {'kind': 'comment', 'moment_id': target},
      );
    }
    await session.login('owner');
    expect(
      session.state.pending.every(
        (row) => row.error == 'OWNER_AUTHORITY_STALE',
      ),
      isTrue,
    );
    final gone = session.state.pending.first;
    await session.disconnect();
    backend.errors['gone'] = const BackendError(
      'MOMENT_NOT_FOUND',
      status: 404,
    );
    backend.errors['offline'] = const BackendError('CONNECTION_UNAVAILABLE');
    await session.login('owner');
    expect(await repo.queuedPacket('a', gone.requestId), isNull);
    expect(session.state.pending.map((row) => row.momentTarget), [
      'offline',
      'present',
    ]);
  });

  test('an erased signed image is purged instead of returning as an editable draft', () async {
    final backend = SizeLimitedBackend(bot('a'))
      ..uploadError = const BackendError('EVENT_ERASED', status: 410);
    final session = await create('a', backend);
    await session.send(
      'erased photo',
      moment: {'kind': 'post'},
      images: [
        (bytes: Uint8List.fromList([1, 2]), mimeType: 'image/png'),
      ],
    );
    final id = session.state.pending.single.requestId;
    await session.login('owner');
    expect(await repo.queuedPacket('a', id), isNull);
    expect(session.state.pending, isEmpty);
  });

  test(
    'full requests during a recent-page read await one reconciliation',
    () async {
      final backend = PausedRecentPage(bot('a'));
      final session = await create('a', backend);
      await session.login('owner');
      await session.send('old cached text');
      await session.sync();
      expect(session.state.turns, hasLength(1));
      backend.pause = true;
      final recent = session.sync();
      await backend.reached.future;
      final full = session.sync(full: true);
      expect(session.sync(full: true), same(full));
      backend.release.complete();
      await recent;
      await full;
      expect(backend.pages, [null, null, 1]);
      expect(session.state.turns, isEmpty);
    },
  );

  test('rejected moments remain editable and other threads keep their queued packets', () async {
    final backend = SizeLimitedBackend(bot('a'));
    final session = await create('a', backend);
    await session.send(
      'picture',
      moment: {'kind': 'post'},
      images: [
        (bytes: Uint8List.fromList([1, 2]), mimeType: 'image/png'),
      ],
    );
    await session.send(
      'comment',
      moment: {'kind': 'comment', 'moment_id': 'moment_a'},
    );
    await session.send(
      'comment',
      moment: {'kind': 'comment', 'moment_id': 'moment_b'},
    );
    expect((await repo.queue('a')).map((item) => item.momentTarget), [
      'post',
      'moment_a',
      'moment_b',
    ]);
    await session.login('owner');
    final rejected = session.state.pending.single;
    expect(rejected.error, 'NATIVE_IMAGE_TOO_LARGE');
    final original = (await repo.queuedPacket('a', rejected.requestId))!;
    expect(original.attachments.single.bytes, [1, 2]);
    await session.send(
      'edited',
      moment: {'kind': 'post'},
      replaceRejected: rejected.requestId,
    );
    await session.sync();
    expect(session.state.pending, isEmpty);
    expect(backend.feed.first.text, 'edited');
    expect(backend.threads['moment_a']!.single.text, 'comment');
    expect(backend.threads['moment_b']!.single.text, 'comment');
    expect(backend.records, isEmpty);
  });

  test(
    'reopen confirms the device and sends while older history is still loading',
    () async {
      final backend = PagedResume(bot('returning'));
      final session = await create('returning', backend);
      expect(session.state.connected, isFalse);
      final connected = session.watch().firstWhere((state) => state.connected);
      backend.authorization.complete();
      await connected;
      await session.send('during catch-up');
      backend.firstPage.complete();
      await backend.reachedLastPage.future;
      expect(backend.submissions, 1);
      final synchronized = session.watch().firstWhere(
        (state) => state.status == '已连接',
      );
      backend.lastPage.complete();
      expect((await synchronized).turns.single.text, 'during catch-up');
      await session.sync();
    },
  );

  test(
    'returning to an open chat immediately receives its verified state',
    () async {
      final backend = DemoBackend(bot('warm'));
      final session = await create('warm', backend);
      await session.login('owner');
      expect((await session.watch().first).connected, isTrue);
      await session.disconnect();
      expect((await session.watch().first).connected, isFalse);
    },
  );

  test('independent live previews do not count unread; revoked stream clears only its Bot', () async {
    final ba = DemoBackend(bot('a'));
    final bb = DemoBackend(bot('b'));
    final a = await create('a', ba);
    final b = await create('b', bb);
    await a.login('a');
    await b.login('b');
    Map<String, dynamic> partial(String text) => {
      'event_id': 'same',
      'sequence': 1,
      'text': 'question',
      'created_at': '2026-11-10T00:00:00Z',
      'state': 'RUNNING',
      'replies': [],
      'redacted': false,
      'preview': {'version': 1, 'text': text, 'state': 'GENERATING'},
    };
    final aUpdate = a.watch().firstWhere((s) => s.turns.isNotEmpty);
    final bUpdate = b.watch().firstWhere((s) => s.turns.isNotEmpty);
    ba.events.add(partial('private A'));
    bb.events.add(partial('private B'));
    expect((await aUpdate).turns.single.preview!.text, 'private A');
    expect((await bUpdate).turns.single.preview!.text, 'private B');
    expect(a.state.unread, 0);
    final revoked = a.watch().firstWhere((s) => !s.connected);
    ba.events.addError(const BackendError('REVOKED', status: 403));
    expect((await revoked).turns.single.preview!.text, isEmpty);
    expect(b.state.turns.single.preview!.text, 'private B');
    expect(b.state.connected, isTrue);
  });

  test('slow Bot A cannot block Bot B or either local outbox', () async {
    final aBackend = DemoBackend(bot('a'));
    final bBackend = DemoBackend(bot('b'));
    final a = await create('a', aBackend);
    final b = await create('b', bBackend);
    await a.login('credential-a');
    await b.login('credential-b');
    final barrier = Completer<void>();
    aBackend.refreshBarrier = barrier.future;
    final stuck = a.sync();
    await a.send('only A');
    await b.send('only B');
    await b.sync();
    // A sync can be blocked indefinitely while B completes its own turn.
    expect(b.state.turns.single.text, 'only B');
    expect(a.state.pending.single.text, 'only A');
    expect(b.state.turns.single.replies.single.text, isNot(contains('only A')));
    barrier.complete();
    await stuck;
    expect(a.state.turns.single.text, 'only A');
  });

  test(
    'an oversized photo can be discarded and later messages are sent',
    () async {
      final backend = SizeLimitedBackend(bot('photo'));
      final session = await create('photo', backend);
      await session.send(
        'photo',
        images: [
          (bytes: Uint8List.fromList([1, 2]), mimeType: 'image/png'),
        ],
      );
      await session.send('下一条');
      await session.login('owner');
      await session.sync();
      expect(backend.rejectedUploads, 1);
      expect(session.state.turns.single.text, '下一条');
      expect(session.state.pending.single.error, 'NATIVE_IMAGE_TOO_LARGE');
      await session.discardRejected();
      expect(session.state.pending, isEmpty);
    },
  );

  test('lost acceptance retries original immutable packet without a second generation', () async {
    final backend = DemoBackend(bot('a'));
    final a = await create('a', backend);
    await a.send('lost acknowledgement');
    final requestId = (await repo.queue('a')).single.requestId;
    final original = (await repo.queuedPacket('a', requestId))!.packet;
    backend.loseNextAcknowledgement = true;
    await a.login('credential');
    expect(
      (await repo.queuedPacket('a', a.state.pending.single.requestId))!.packet,
      original,
    );
    expect(a.state.connected, isFalse);
    await a.sync();
    expect(backend.submissions, 2);
    expect(backend.generations, 1);
    expect(a.state.pending, isEmpty);
    expect(a.state.turns, hasLength(1));
    await a.sync();
    expect(backend.submissions, 2);
  });

  test(
    'disconnect during refresh prevents later sends and stale connected state',
    () async {
      final backend = DemoBackend(bot('a'));
      final a = await create('a', backend);
      await a.login('credential');
      final barrier = Completer<void>();
      backend.refreshBarrier = barrier.future;
      final inFlight = a.sync();
      await a.send('keep local');
      await a.disconnect();
      barrier.complete();
      await inFlight;
      expect(backend.submissions, 0);
      expect(a.state.connected, isFalse);
      expect((await repo.queue('a')).single.text, 'keep local');
      backend.refreshBarrier = null;
      await a.login('credential');
      expect(backend.generations, 1);
      expect(a.state.connected, isTrue);
    },
  );
  test(
    'registry disposal completes with the real SQLite watch and stops all Bots',
    () async {
      final profile = bot('registered');
      await repo.addBot(profile);
      final registry = SessionRegistry(repo, DemoBackend.new);
      await registry.session(profile).loaded;
      await registry.close().timeout(const Duration(seconds: 2));
    },
  );
}
