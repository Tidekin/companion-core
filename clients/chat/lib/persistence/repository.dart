import 'package:drift/drift.dart';
import 'package:flutter/foundation.dart' show listEquals;

import '../chat/models.dart';
import 'database.dart';
import 'vault.dart';

class TurnWindow {
  TurnWindow.empty(this.botId);
  final String botId;
  final _rows = <String, ({List<int> payload, ChatTurn turn})>{};
  List<ChatTurn> get turns =>
      List.unmodifiable(_rows.values.map((entry) => entry.turn));
}

class ChatRepository {
  ChatRepository(this.db, this.cipher);
  final ChatDatabase db;
  final CacheCipher cipher;

  Future<List<BotProfile>> bots() async => (await db.select(db.botRows).get())
      .map(
        (row) => BotProfile(
          id: row.botId,
          name: row.displayName,
          backend: row.backend,
          endpoint: Uri.parse(row.endpoint),
        ),
      )
      .toList();

  Stream<List<BotProfile>> watchBots() => db
      .select(db.botRows)
      .watch()
      .map(
        (rows) => rows
            .map(
              (row) => BotProfile(
                id: row.botId,
                name: row.displayName,
                backend: row.backend,
                endpoint: Uri.parse(row.endpoint),
              ),
            )
            .toList(),
      );

  Future<void> addBot(BotProfile bot) async {
    await db
        .into(db.botRows)
        .insert(
          BotRowsCompanion.insert(
            botId: bot.id,
            displayName: bot.name.trim(),
            backend: bot.backend,
            endpoint: bot.endpoint.origin,
          ),
        );
  }

  Future<Object?> meta(String botId, String name) async {
    final row =
        await (db.select(db.metaRows)
              ..where((r) => r.botId.equals(botId) & r.name.equals(name)))
            .getSingleOrNull();
    return row == null ? null : cipher.open(botId, 'meta/$name', row.payload);
  }

  Future<void> setMeta(String botId, String name, Object? value) async {
    final bytes = await cipher.seal(botId, 'meta/$name', value);
    await db
        .into(db.metaRows)
        .insertOnConflictUpdate(
          MetaRowsCompanion.insert(botId: botId, name: name, payload: bytes),
        );
  }

  Future<List<ChatTurn>> turns(String botId) async =>
      (await readTurnWindow(botId)).turns;

  Future<TurnWindow> readTurnWindow(
    String botId, {
    TurnWindow? previous,
  }) async {
    final rows =
        await (db.select(db.turnRows)
              ..where((r) => r.botId.equals(botId))
              ..orderBy([(r) => OrderingTerm.desc(r.sequence)])
              ..limit(200))
            .get();
    final result = TurnWindow.empty(botId);
    for (final row in rows.reversed) {
      final old = previous?.botId == botId
          ? previous?._rows[row.eventId]
          : null;
      if (old != null && listEquals(old.payload, row.payload)) {
        result._rows[row.eventId] = old;
        continue;
      }
      final value = await cipher.open(
        botId,
        'turn/${row.eventId}',
        row.payload,
      );
      result._rows[row.eventId] = (
        payload: row.payload,
        turn: ChatTurn.fromJson(Map<String, dynamic>.from(value! as Map)),
      );
    }
    return result;
  }

  Future<void> merge(String botId, List<Map<String, dynamic>> items) async {
    await db.transaction(() async {
      for (var item in items) {
        final eventId = item['event_id'] as String;
        final row =
            await (db.select(db.turnRows)..where(
                  (r) => r.botId.equals(botId) & r.eventId.equals(eventId),
                ))
                .getSingleOrNull();
        if (row != null) {
          final previous = Map<String, dynamic>.from(
            (await cipher.open(botId, 'turn/$eventId', row.payload))! as Map,
          );
          if (previous['redacted'] == true) continue;
          if (item['redacted'] != true) {
            const terminal = {'SUCCEEDED', 'FAILED', 'CANCELLED'};
            final erased = <String, Map>{
              for (final reply in [
                ...previous['replies'] as List,
                ...item['replies'] as List,
              ])
                if (reply['content_erased'] == true)
                  reply['message_id'] as String: reply as Map,
            };
            if (erased.isNotEmpty) {
              final incoming = item['replies'] as List;
              final ids = incoming.map((reply) => reply['message_id']).toSet();
              item = {
                ...item,
                'preview': null,
                'replies': [
                  for (final reply in incoming)
                    if (erased.containsKey(reply['message_id']))
                      {
                        ...reply as Map,
                        'text': '',
                        'content_erased': true,
                        'sticker': false,
                        'quote': null,
                      }
                    else
                      reply,
                  for (final entry in erased.entries)
                    if (!ids.contains(entry.key)) entry.value,
                ],
              };
              if (terminal.contains(previous['state']) &&
                  !terminal.contains(item['state'])) {
                item['state'] = previous['state'];
              }
            } else {
              if (terminal.contains(previous['state']) &&
                  !terminal.contains(item['state'])) {
                continue;
              }
              final before = previous['preview'] as Map?;
              final after = item['preview'] as Map?;
              final oldVersion = before?['version'] as int? ?? 0;
              final newVersion = after?['version'] as int? ?? 0;
              if (oldVersion > newVersion) continue;
              const priority = {
                'GENERATING': 0,
                'WAITING': 1,
                'INTERRUPTED': 2,
                'COMPLETE': 3,
                'WITHDRAWN': 4,
              };
              if (before != null &&
                  oldVersion == newVersion &&
                  (priority[before['state']] ?? 0) >
                      (priority[after?['state']] ?? 0)) {
                item = {...item, 'preview': before};
              }
            }
          }
        }
        final bytes = await cipher.seal(botId, 'turn/$eventId', item);
        await db
            .into(db.turnRows)
            .insertOnConflictUpdate(
              TurnRowsCompanion.insert(
                botId: botId,
                eventId: eventId,
                sequence: item['sequence'] as int,
                payload: bytes,
              ),
            );
        if (item['redacted'] == true ||
            {'SUCCEEDED', 'FAILED', 'CANCELLED'}.contains(item['state'])) {
          await (db.delete(db.queueRows)..where(
                (r) => r.botId.equals(botId) & r.eventId.equals(eventId),
              ))
              .go();
        }
      }
    });
  }

  Future<void> withdrawPreviews(String botId) async {
    final rows = await (db.select(
      db.turnRows,
    )..where((r) => r.botId.equals(botId))).get();
    final items = <Map<String, dynamic>>[];
    for (final row in rows) {
      final item = Map<String, dynamic>.from(
        (await cipher.open(botId, 'turn/${row.eventId}', row.payload))! as Map,
      );
      if (item['preview'] case final Map preview) {
        if (preview['text'] != '') {
          items.add({
            ...item,
            'preview': {...preview, 'text': '', 'state': 'WITHDRAWN'},
          });
        }
      }
    }
    await merge(botId, items);
  }

  Future<void> reconcile(String botId, Set<String> present) async {
    await (db.delete(
      db.turnRows,
    )..where((r) => r.botId.equals(botId) & r.eventId.isNotIn(present))).go();
  }

  Future<void> enqueue(
    String botId,
    PendingMessage message, {
    String? replaceRejected,
  }) async {
    final summary = message.summary;
    final bytes = await cipher.seal(botId, 'queue/${message.requestId}', {
      'text': message.text,
      'packet': message.packet,
    });
    final display = await _sealSummary(botId, summary);
    await db.transaction(() async {
      final table = db.queueRows;
      final target = summary.momentTarget;
      if (target != null && replaceRejected != null) {
        final removed =
            await (db.delete(table)..where(
                  (r) =>
                      r.botId.equals(botId) &
                      r.requestId.equals(replaceRejected) &
                      r.momentTarget.equals(target) &
                      r.error.isNotNull() &
                      r.admitted.equals(false),
                ))
                .go();
        if (removed != 1) throw const BackendError('这条待发送记录已变更');
      }
      final count = table.requestId.count();
      final row =
          await (db.selectOnly(table)
                ..addColumns([count])
                ..where(table.botId.equals(botId)))
              .getSingle();
      if (row.read(count)! >= 100) throw const BackendError('待发送消息已满，请先同步。');
      if (target != null) {
        final existing =
            await (db.selectOnly(table)
                  ..addColumns([table.requestId])
                  ..where(
                    table.botId.equals(botId) &
                        table.momentTarget.equals(target),
                  ))
                .getSingleOrNull();
        if (existing != null) throw const BackendError('请先处理待发送的动态或评论');
      }
      await db
          .into(table)
          .insert(
            QueueRowsCompanion.insert(
              botId: botId,
              requestId: message.requestId,
              eventId: Value(message.eventId),
              payload: bytes,
              summary: Value(display),
              momentTarget: Value(target),
              ordinal: DateTime.now().microsecondsSinceEpoch,
            ),
          );
    });
  }

  Future<Uint8List> _sealSummary(String botId, QueuedMessage item) =>
      cipher.seal(botId, 'queue-summary/${item.requestId}', {
        'text': item.text,
        'image_count': item.imageCount,
      });

  Future<List<QueuedMessage>> queue(String botId) async {
    final q = db.queueRows;
    final rows =
        await (db.selectOnly(q)
              ..addColumns([
                q.requestId,
                q.eventId,
                q.admitted,
                q.error,
                q.summary,
                q.momentTarget,
              ])
              ..where(q.botId.equals(botId))
              ..orderBy([
                OrderingTerm.asc(q.ordinal),
                OrderingTerm.asc(q.requestId),
              ]))
            .get();
    final result = <QueuedMessage>[];
    for (final row in rows) {
      final id = row.read(q.requestId)!;
      final bytes = row.read(q.summary);
      if (bytes == null) {
        // Version 1 kept the display text inside the signed packet.
        final old = await queuedPacket(botId, id);
        if (old == null) continue;
        final item = old.summary;
        await (db.update(
          q,
        )..where((r) => r.botId.equals(botId) & r.requestId.equals(id))).write(
          QueueRowsCompanion(summary: Value(await _sealSummary(botId, item))),
        );
        result.add(item);
        continue;
      }
      final value =
          (await cipher.open(botId, 'queue-summary/$id', bytes)) as Map;
      result.add((
        requestId: id,
        eventId: row.read(q.eventId),
        admitted: row.read(q.admitted)!,
        error: row.read(q.error),
        text: value['text'] as String,
        imageCount: value['image_count'] as int,
        momentTarget: row.read(q.momentTarget),
      ));
    }
    return result;
  }

  Future<PendingMessage?> queuedPacket(String botId, String requestId) async {
    final row =
        await (db.select(db.queueRows)..where(
              (r) => r.botId.equals(botId) & r.requestId.equals(requestId),
            ))
            .getSingleOrNull();
    if (row == null) return null;
    final value =
        (await cipher.open(botId, 'queue/$requestId', row.payload)) as Map;
    return PendingMessage(
      requestId: requestId,
      text: value['text'] as String,
      packet: Map<String, dynamic>.from(value['packet'] as Map),
      eventId: row.eventId,
      admitted: row.admitted,
      error: row.error,
    );
  }

  Future<void> removeQueued(String botId, String requestId) async {
    await (db.delete(db.queueRows)
          ..where((r) => r.botId.equals(botId) & r.requestId.equals(requestId)))
        .go();
  }

  Future<void> forgetQueuedMoment(String botId, String momentId) async {
    await (db.delete(db.queueRows)..where(
          (r) =>
              r.botId.equals(botId) &
              (r.momentTarget.equals(momentId) |
                  (r.momentTarget.equals('post') & r.eventId.equals(momentId))),
        ))
        .go();
  }

  Future<void> accepted(String botId, String requestId, String eventId) async {
    await (db.update(db.queueRows)
          ..where((r) => r.botId.equals(botId) & r.requestId.equals(requestId)))
        .write(
          QueueRowsCompanion(
            admitted: const Value(true),
            eventId: Value(eventId),
            error: const Value(null),
          ),
        );
  }

  Future<void> rejected(String botId, String requestId, String code) async {
    await (db.update(db.queueRows)
          ..where((r) => r.botId.equals(botId) & r.requestId.equals(requestId)))
        .write(QueueRowsCompanion(error: Value(code)));
  }

  Future<void> discardRejected(String botId, {String? momentRequestId}) async {
    await (db.delete(db.queueRows)..where(
          (r) =>
              r.botId.equals(botId) &
              (momentRequestId == null
                  ? r.momentTarget.isNull()
                  : r.momentTarget.isNotNull() &
                        r.requestId.equals(momentRequestId)) &
              r.admitted.equals(false) &
              r.error.isNotNull(),
        ))
        .go();
  }

  Future<Set<String>> viewed(String botId) async =>
      (await (db.select(
            db.viewedReplies,
          )..where((r) => r.botId.equals(botId))).get())
          .map((r) => r.messageId)
          .toSet();

  Future<void> markViewed(String botId, Iterable<String> messageIds) async {
    await db.batch((batch) {
      batch.insertAllOnConflictUpdate(
        db.viewedReplies,
        messageIds.map(
          (id) => ViewedRepliesCompanion.insert(botId: botId, messageId: id),
        ),
      );
    });
  }
}
