import 'dart:convert';
import 'dart:io';

import 'package:cryptography/cryptography.dart';
import 'package:drift/native.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:companion_chat/chat/models.dart';
import 'package:companion_chat/persistence/database.dart';
import 'package:companion_chat/persistence/repository.dart';
import 'package:companion_chat/persistence/vault.dart';

class ReadingCipher extends CacheCipher {
  ReadingCipher(super.vault);
  final packetsRead = <String>[];
  @override
  Future<Object?> open(String botId, String purpose, List<int> value) {
    if (purpose.startsWith('queue/')) packetsRead.add(purpose);
    return super.open(botId, purpose, value);
  }
}

Map<String, dynamic> turn(String text) => {
  'event_id': 'same-event',
  'sequence': 1,
  'text': text,
  'created_at': '2026-11-10T00:00:00Z',
  'state': 'SUCCEEDED',
  'redacted': false,
  'uncertain': false,
  'error': null,
  'replies': [
    {'message_id': 'same-reply', 'text': 'reply $text', 'state': 'SENT'},
  ],
};

void main() {
  test('v1 queues migrate once and summaries and capacity checks skip the signed packets', () async {
    final folder = await Directory.systemTemp.createTemp('companion-v1-queue-');
    addTearDown(() => folder.delete(recursive: true));
    final file = File('${folder.path}/chat.db');
    final vault = MemoryVault();
    final db = ChatDatabase(NativeDatabase(file));
    final old = ChatRepository(db, CacheCipher(vault));
    await old.addBot(
      BotProfile(id: 'a', name: 'A', endpoint: Uri.parse('https://a.test')),
    );
    const message = PendingMessage(
      requestId: 'original',
      text: 'private photo',
      eventId: 'same-event',
      packet: {
        'capture': {'signature': 'original-signature'},
        'images': [
          {'data_base64': 'AQI=', 'mime_type': 'image/png'},
        ],
      },
    );
    await old.enqueue('a', message);
    await db.customStatement('ALTER TABLE queue_rows DROP COLUMN summary');
    await db.customStatement(
      'ALTER TABLE queue_rows DROP COLUMN moment_target',
    );
    await db.customStatement('PRAGMA user_version = 1');
    await db.close();
    final restored = ChatDatabase(NativeDatabase(file));
    addTearDown(restored.close);
    final cipher = ReadingCipher(vault);
    final repo = ChatRepository(restored, cipher);
    final first = (await repo.queue('a')).single;
    expect((first.text, first.imageCount), ('private photo', 1));
    expect(cipher.packetsRead, ['queue/original']);
    cipher.packetsRead.clear();
    for (var n = 1; n < 100; n++) {
      await repo.enqueue(
        'a',
        PendingMessage(requestId: 'r$n', text: '', packet: const {}),
      );
    }
    expect(await repo.queue('a'), hasLength(100));
    await expectLater(
      repo.enqueue(
        'a',
        const PendingMessage(requestId: 'over', text: '', packet: {}),
      ),
      throwsA(isA<BackendError>()),
    );
    expect(cipher.packetsRead, isEmpty);
    expect((await repo.queuedPacket('a', 'original'))!.packet, message.packet);
    expect(cipher.packetsRead, ['queue/original']);
    await repo.merge('a', [
      {...turn(''), 'redacted': true, 'replies': []},
    ]);
    expect(await repo.queuedPacket('a', 'original'), isNull);
  });
  test(
    'display window reuses only unchanged ciphertext from the same bot',
    () async {
      final db = ChatDatabase(NativeDatabase.memory());
      addTearDown(db.close);
      final repo = ChatRepository(db, CacheCipher(MemoryVault()));
      for (final id in ['a', 'b']) {
        await repo.addBot(
          BotProfile(id: id, name: id, endpoint: Uri.parse('https://$id.test')),
        );
        await repo.merge(id, [turn(id)]);
      }
      final first = await repo.readTurnWindow('a');
      final again = await repo.readTurnWindow('a', previous: first);
      expect(again.turns.single, same(first.turns.single));
      expect(
        (await repo.readTurnWindow('b', previous: first)).turns.single.text,
        'b',
      );
      await repo.merge('a', [
        {...turn(''), 'redacted': true, 'replies': []},
      ]);
      final erased = await repo.readTurnWindow('a', previous: first);
      expect(erased.turns.single.redacted, isTrue);
      expect(erased.turns.single.replies, isEmpty);
      expect(erased.turns.single.text, isEmpty);
      await repo.reconcile('a', {});
      expect((await repo.readTurnWindow('a', previous: first)).turns, isEmpty);
    },
  );

  test(
    'reply erasure overrides an old preview and survives late frames',
    () async {
      final db = ChatDatabase(NativeDatabase.memory());
      final repo = ChatRepository(db, CacheCipher(MemoryVault()));
      await repo.addBot(
        BotProfile(id: 'a', name: 'A', endpoint: Uri.parse('https://a.test')),
      );
      final original = {
        ...turn('owner retained'),
        'preview': {'version': 8, 'state': 'COMPLETE', 'text': ''},
      };
      await repo.merge('a', [original]);
      await repo.merge('a', [
        {
          ...turn('owner retained'),
          'replies': [
            {
              'message_id': 'same-reply',
              'state': 'SENT',
              'text': '',
              'content_erased': true,
            },
          ],
        },
      ]);
      await repo.merge('a', [
        original,
        {
          ...original,
          'state': 'RUNNING',
          'replies': [],
          'preview': {
            'version': 9,
            'state': 'GENERATING',
            'text': 'old private preview',
          },
        },
      ]);
      final value = (await repo.turns('a')).single;
      expect(value.text, 'owner retained');
      expect(value.state, 'SUCCEEDED');
      expect(value.preview, isNull);
      expect(value.replies.single.text, isEmpty);
      expect(value.replies.single.contentErased, isTrue);
      await db.close();
    },
  );
  test(
    'late frames cannot resurrect withdrawn, completed or erased previews',
    () async {
      final db = ChatDatabase(NativeDatabase.memory());
      final repo = ChatRepository(db, CacheCipher(MemoryVault()));
      await repo.addBot(
        BotProfile(id: 'a', name: 'a', endpoint: Uri.parse('https://a.test')),
      );
      final generating = {
        ...turn('original'),
        'state': 'RUNNING',
        'replies': [],
        'preview': {'version': 2, 'state': 'GENERATING', 'text': 'partial'},
      };
      await repo.merge('a', [generating]);
      await repo.withdrawPreviews('a');
      await repo.merge('a', [generating]);
      expect((await repo.turns('a')).single.preview!.text, isEmpty);
      final finalTurn = {
        ...turn('original'),
        'preview': {'version': 3, 'state': 'COMPLETE', 'text': ''},
      };
      await repo.merge('a', [finalTurn]);
      await repo.merge('a', [generating]);
      expect((await repo.turns('a')).single.state, 'SUCCEEDED');
      expect((await repo.turns('a')).single.replies, hasLength(1));
      await repo.merge('a', [
        {...finalTurn, 'text': '', 'replies': [], 'redacted': true},
      ]);
      await repo.merge('a', [finalTurn, generating]);
      final erased = (await repo.turns('a')).single;
      expect(erased.text, isEmpty);
      expect(erased.replies, isEmpty);
      expect(erased.redacted, isTrue);
      await db.close();
    },
  );
  test('identical backend message IDs, drafts and unread marks remain scoped to each Bot', () async {
    final db = ChatDatabase(NativeDatabase.memory());
    final vault = MemoryVault();
    final repo = ChatRepository(db, CacheCipher(vault));
    for (final id in ['a', 'b']) {
      await repo.addBot(
        BotProfile(id: id, name: id, endpoint: Uri.parse('https://$id.test')),
      );
      await repo.setMeta(id, 'draft', 'draft $id');
      await repo.merge(id, [turn('private $id')]);
    }
    expect((await repo.turns('a')).single.text, 'private a');
    expect((await repo.turns('b')).single.text, 'private b');
    expect(await repo.meta('a', 'draft'), 'draft a');
    expect(await repo.meta('b', 'draft'), 'draft b');
    await repo.markViewed('a', ['same-reply']);
    expect(await repo.viewed('a'), {'same-reply'});
    expect(await repo.viewed('b'), isEmpty);
    await repo.merge('a', [
      {...turn(''), 'redacted': true, 'replies': []},
    ]);
    expect((await repo.turns('a')).single.redacted, isTrue);
    expect((await repo.turns('b')).single.text, 'private b');
    await db.close();
  });

  test('SQLite body and immutable pending packet recover with authenticated encryption', () async {
    final folder = await Directory.systemTemp.createTemp('companion-cache-');
    final file = File('${folder.path}/chat.db');
    final vault = MemoryVault();
    final db = ChatDatabase(NativeDatabase(file));
    final repo = ChatRepository(db, CacheCipher(vault));
    await repo.addBot(
      BotProfile(id: 'a', name: 'A', endpoint: Uri.parse('https://a.test')),
    );
    const secret = 'private payload must stay encrypted';
    const packet = PendingMessage(
      requestId: 'request',
      text: secret,
      eventId: 'event',
      packet: {'original_authority': 3, 'signature': 'original-signature'},
    );
    await repo.enqueue('a', packet);
    await repo.merge('a', [turn(secret)]);
    await db.close();
    expect(
      utf8.decode(await file.readAsBytes(), allowMalformed: true),
      isNot(contains(secret)),
    );
    final restoredDb = ChatDatabase(NativeDatabase(file));
    final restored = ChatRepository(restoredDb, CacheCipher(vault));
    expect(
      (await restored.queuedPacket('a', 'request'))!.packet,
      packet.packet,
    );
    expect((await restored.turns('a')).single.text, secret);
    final cipher = CacheCipher(vault);
    final protected = await cipher.seal('a', 'turn/example', {'text': secret});
    await expectLater(
      cipher.open('b', 'turn/example', protected),
      throwsA(isA<SecretBoxAuthenticationError>()),
    );
    await restoredDb.close();
    await folder.delete(recursive: true);
  });
}
