import 'dart:async';
import 'dart:typed_data';

import 'package:companion_chat/chat/core_backend.dart';
import 'package:companion_chat/chat/models.dart';
import 'package:companion_chat/dev/demo_backend.dart';
import 'package:companion_chat/persistence/repository.dart';
import 'package:companion_chat/persistence/vault.dart';
import 'package:companion_chat/ui/moments.dart';
import 'package:companion_chat/ui/providers.dart';
import 'package:companion_chat/ui/theme.dart';
import 'package:flutter/material.dart';
import 'package:flutter_riverpod/flutter_riverpod.dart';
import 'package:flutter_test/flutter_test.dart';

class EmptyRepository implements ChatRepository {
  @override
  dynamic noSuchMethod(Invocation invocation) => throw UnimplementedError();
  @override
  Future<List<BotProfile>> bots() async => [];
  @override
  Stream<List<BotProfile>> watchBots() => Stream.value([]);
  @override
  Future<TurnWindow> readTurnWindow(
    String botId, {
    TurnWindow? previous,
  }) async => TurnWindow.empty(botId);
  @override
  Future<List<QueuedMessage>> queue(String botId) async => [
    for (final packet in packets.values) packet.summary,
  ];
  final packets = <String, PendingMessage>{};
  @override
  Future<PendingMessage?> queuedPacket(String botId, String requestId) async =>
      packets[requestId];
  @override
  Future<void> enqueue(
    String botId,
    PendingMessage message, {
    String? replaceRejected,
  }) async {
    packets.remove(replaceRejected);
    packets[message.requestId] = message;
  }

  @override
  Future<void> removeQueued(String botId, String requestId) async {
    packets.remove(requestId);
  }

  @override
  Future<void> reconcile(String botId, Set<String> present) async {}
  @override
  Future<void> merge(String botId, List<Map<String, dynamic>> items) async {}
  @override
  Future<Object?> meta(String botId, String name) async => null;
  @override
  Future<void> setMeta(String botId, String name, Object? value) async {}
  @override
  Future<Set<String>> viewed(String botId) async => {};
  @override
  Future<void> markViewed(String botId, Iterable<String> ids) async {}
}

class RecordingBackend extends DemoBackend {
  RecordingBackend(super.bot);
  final pictures = <String>[];

  @override
  Future<Uint8List> momentImage(String momentId, int slot) {
    pictures.add('$momentId/$slot');
    return super.momentImage(momentId, slot);
  }
}

class RecordingSends extends DemoBackend {
  RecordingSends(super.bot);
  final submitted = <PendingMessage>[];
  @override
  Future<String> submit(PendingMessage message) {
    submitted.add(message);
    return super.submit(message);
  }
}

class PausedFeedBackend extends DemoBackend {
  PausedFeedBackend(super.bot);
  final first = Completer<MomentPage>();
  int reads = 0;
  int anniversaries = 0;

  @override
  Future<MomentPage> moments({String? before}) {
    reads++;
    return reads == 1 ? first.future : super.moments(before: before);
  }

  @override
  Future<List<Moment>> momentMemories() async {
    anniversaries++;
    return super.momentMemories();
  }
}

final bot = BotProfile(
  id: 'a',
  name: '鲸鲸',
  endpoint: Uri.parse('https://a.test'),
);

void main() {
  test('relative times are short and local', () {
    final now = DateTime(2026, 11, 16, 20);
    expect(momentTime(now.subtract(const Duration(seconds: 20)), now), '刚刚');
    expect(momentTime(now.subtract(const Duration(minutes: 5)), now), '5 分钟前');
    expect(momentTime(DateTime(2026, 11, 16, 9, 7), now), '今天 09:07');
    expect(momentTime(DateTime(2026, 11, 2, 9, 7), now), '11月2日 09:07');
  });

  test('a moment reads Core fields and keeps the original wording', () {
    final moment = Moment.fromJson({
      'id': 'moment_1',
      'text': '今天主人告诉了我他的生日，我要牢牢记下来。',
      'trigger': 'MEMORY',
      'created_at': '2026-11-16T12:00:00Z',
      'liked': true,
    });
    expect(
      (moment.id, moment.trigger, moment.liked),
      ('moment_1', 'MEMORY', true),
    );
    expect(moment.withLiked(false).text, moment.text);
  });

  (ProviderContainer, DemoBackend) setUp([DemoBackend? supplied]) {
    final backend = supplied ?? DemoBackend(bot);
    final container = ProviderContainer(
      overrides: [
        repositoryProvider.overrideWithValue(EmptyRepository()),
        vaultProvider.overrideWithValue(MemoryVault()),
        backendFactoryProvider.overrideWithValue((_) => backend),
        profileProvider.overrideWith((ref, _) => Stream.value(null)),
      ],
    );
    return (container, backend);
  }

  Future<void> close(WidgetTester tester, ProviderContainer container) async {
    await tester.pumpWidget(const SizedBox());
    container.dispose();
    await tester.pump(const Duration(seconds: 3));
  }

  Widget host(ProviderContainer container, Widget child) =>
      UncontrolledProviderScope(
        container: container,
        child: MaterialApp(
          theme: warmTheme(),
          home: Scaffold(body: child),
        ),
      );

  for (final comment in [false, true]) {
    testWidgets(
      'double tap and page reopen after lost acknowledgement reuse the same ${comment ? "comment" : "post"}',
      (tester) async {
        final backend = RecordingSends(bot);
        final (container, _) = setUp(backend);
        await container.read(registryProvider).session(bot).login('owner');
        final id = backend.feed.single.id;
        final thread = find.byKey(ValueKey('moment_comments_$id'));
        Future<void> open() async {
          await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
          await tester.pumpAndSettle();
          if (comment) {
            await tester.ensureVisible(thread);
            await tester.tap(thread);
            await tester.pumpAndSettle();
          }
        }

        await open();
        final field = find.byKey(
          ValueKey(comment ? 'moment_comment_text_$id' : 'moment_post_text'),
        );
        final button = find.byKey(
          ValueKey(comment ? 'moment_comment_send_$id' : 'moment_post_send'),
        );
        await tester.enterText(field, 'one intent');
        backend.loseNextAcknowledgement = true;
        // Invoke both callbacks before Flutter can rebuild a disabled button.
        final tap = comment
            ? tester.widget<IconButton>(button).onPressed!
            : tester.widget<FilledButton>(button).onPressed!;
        tap();
        tap();
        await tester.pumpAndSettle();
        expect(backend.submitted, hasLength(1));
        await tester.pumpWidget(host(container, const SizedBox()));
        await tester.pumpAndSettle();
        await open();
        final retry = find.text('待确认 · 重新同步');
        await tester.ensureVisible(retry);
        await tester.tap(retry);
        await tester.pumpAndSettle();
        expect(backend.submitted, hasLength(2));
        expect(
          backend.submitted.last.requestId,
          backend.submitted.first.requestId,
        );
        expect(backend.submitted.last.packet, backend.submitted.first.packet);
        expect(
          comment
              ? backend.threads[id]!.length
              : backend.feed.where((post) => post.mine).length,
          1,
        );
        expect(backend.records, isEmpty);
        expect(retry, findsNothing);
        await close(tester, container);
      },
    );
  }

  testWidgets('older moments load through the cursor at the end of the feed', (
    tester,
  ) async {
    final (container, backend) = setUp();
    backend.feed
      ..clear()
      ..addAll(
        List.generate(
          31,
          (i) => Moment.fromJson({
            'id': 'moment_$i',
            'text': '动态第 $i 条',
            'trigger': 'LIFE',
            'created_at': '2026-11-16T12:00:00Z',
            'liked': false,
          }),
        ),
      );
    await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
    await tester.pumpAndSettle();
    final more = find.text('加载更早的动态');
    final list = find.byType(Scrollable).first;
    await tester.scrollUntilVisible(more, 550, scrollable: list);
    await tester.tap(more);
    await tester.pumpAndSettle();
    await tester.scrollUntilVisible(
      find.text('动态第 30 条'),
      300,
      scrollable: list,
    );
    expect(more, findsNothing);
    await close(tester, container);
  });

  testWidgets(
    'a burst of feed changes invalidates the old read and shares one refresh',
    (tester) async {
      final backend = PausedFeedBackend(bot);
      final (container, _) = setUp(backend);
      await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
      await tester.pump();
      for (var index = 0; index < 12; index++) {
        backend.momentChanges.add(null);
      }
      await tester.pump();
      expect(backend.reads, 1);
      backend.first.complete((items: <Moment>[], nextCursor: null));
      await tester.pumpAndSettle();
      expect((backend.reads, backend.anniversaries), (2, 1));
      expect(find.text(backend.feed.single.text), findsOneWidget);
      await close(tester, container);
    },
  );

  testWidgets('older comments prepend while the newest comments stay visible', (
    tester,
  ) async {
    final (container, backend) = setUp();
    final id = backend.feed.single.id;
    backend.threads[id] = List.generate(
      61,
      (i) => MomentComment(author: 'owner', text: '评论 [$i]'),
    );
    await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
    await tester.pumpAndSettle();
    await tester.tap(find.byKey(ValueKey('moment_comments_$id')));
    await tester.pumpAndSettle();
    expect(find.textContaining('评论 [0]'), findsNothing);
    expect(find.textContaining('评论 [60]'), findsOneWidget);
    final older = find.text('查看更早的评论');
    await tester.ensureVisible(older);
    await tester.tap(older);
    await tester.pumpAndSettle();
    expect(find.textContaining('评论 [0]'), findsOneWidget);
    expect(find.textContaining('评论 [60]'), findsOneWidget);
    expect(older, findsNothing);
    await close(tester, container);
  });

  testWidgets('the owner posts and comments; both stay under the moments', (
    tester,
  ) async {
    final (container, backend) = setUp();
    await container.read(registryProvider).session(bot).login('owner');
    await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(const ValueKey('moment_post_text')),
      '今天去爬山了',
    );
    await tester.tap(find.byKey(const ValueKey('moment_post_send')));
    await tester.pumpAndSettle();
    expect(backend.feed.first.mine, isTrue);
    expect(find.text('今天去爬山了'), findsOneWidget);
    expect(backend.records, isEmpty);
    final hers = backend.feed.last;
    await tester.tap(find.byKey(ValueKey('moment_comments_${hers.id}')));
    await tester.pumpAndSettle();
    await tester.enterText(
      find.byKey(ValueKey('moment_comment_text_${hers.id}')),
      '我也想看看',
    );
    await tester.tap(find.byKey(ValueKey('moment_comment_send_${hers.id}')));
    await tester.pumpAndSettle();
    expect(backend.threads[hers.id]!.single.text, '我也想看看');
    expect(find.textContaining('我也想看看'), findsOneWidget);
    await close(tester, container);
  });

  testWidgets('her picture loads from the moment route; drawing shows a note', (
    tester,
  ) async {
    final backend = RecordingBackend(bot);
    final container = ProviderContainer(
      overrides: [
        repositoryProvider.overrideWithValue(EmptyRepository()),
        vaultProvider.overrideWithValue(MemoryVault()),
        backendFactoryProvider.overrideWithValue((_) => backend),
        profileProvider.overrideWith((ref, _) => Stream.value(null)),
      ],
    );
    final hers = backend.feed.single;
    backend.feed
      ..clear()
      ..add(
        Moment(
          id: hers.id,
          text: hers.text,
          trigger: hers.trigger,
          createdAt: hers.createdAt,
          liked: false,
          imagePending: true,
        ),
      );
    await tester.pumpWidget(host(container, MomentsPanel(bot: bot)));
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('moment_image_pending')), findsOneWidget);
    backend.feed[0] = Moment(
      id: hers.id,
      text: hers.text,
      trigger: hers.trigger,
      createdAt: hers.createdAt,
      liked: false,
      imageSlots: const [0],
    );
    backend.momentChanges.add(null);
    await tester.pumpAndSettle();
    expect(find.byKey(const ValueKey('moment_image_pending')), findsNothing);
    expect(backend.pictures, ['${hers.id}/0']);
    await close(tester, container);
  });

  testWidgets('her new post shows a chat card until it is dismissed', (
    tester,
  ) async {
    final (container, backend) = setUp();
    await tester.pumpWidget(host(container, MomentPreviewCard(bot: bot)));
    await tester.pumpAndSettle();
    expect(find.textContaining(backend.feed.single.text), findsOneWidget);
    await tester.tap(find.byTooltip('知道了'));
    await tester.pumpAndSettle();
    expect(find.textContaining(backend.feed.single.text), findsNothing);
    await close(tester, container);
  });

  testWidgets('the feed shows her posts and the like reaches Core', (
    tester,
  ) async {
    final backend = DemoBackend(bot);
    final container = ProviderContainer(
      overrides: [
        repositoryProvider.overrideWithValue(EmptyRepository()),
        vaultProvider.overrideWithValue(MemoryVault()),
        backendFactoryProvider.overrideWithValue((_) => backend),
        profileProvider.overrideWith((ref, _) => Stream.value(null)),
      ],
    );
    await tester.pumpWidget(
      UncontrolledProviderScope(
        container: container,
        child: MaterialApp(
          theme: warmTheme(),
          home: Scaffold(body: MomentsPanel(bot: bot)),
        ),
      ),
    );
    await tester.pumpAndSettle();
    final moment = backend.feed.single;
    expect(find.text(moment.text), findsOneWidget);
    expect(find.text('只有你能看到'), findsOneWidget);
    await tester.tap(find.byKey(ValueKey('moment_like_${moment.id}')));
    await tester.pumpAndSettle();
    expect(backend.feed.single.liked, isTrue);
    expect(find.byIcon(Icons.favorite_rounded), findsOneWidget);
    await tester.tap(find.byKey(ValueKey('moment_menu_${moment.id}')));
    await tester.pumpAndSettle();
    await tester.tap(find.text('隐藏'));
    await tester.pumpAndSettle();
    expect(backend.feed, isEmpty);
    expect(find.textContaining('还没有发过动态'), findsOneWidget);
    await tester.pumpWidget(const SizedBox());
    container.dispose();
    await tester.pump(const Duration(seconds: 3));
  });
}
