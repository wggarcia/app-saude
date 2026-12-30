import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';

import 'package:app_saude/servicos/alerta_inbox_service.dart';

void main() {
  const alertas = [
    {'id': 1, 'titulo': 'Dengue', 'mensagem': 'a'},
    {'id': 2, 'titulo': 'Gripe', 'mensagem': 'b'},
  ];

  setUp(() => SharedPreferences.setMockInitialValues({}));

  test('alerta removido não volta na sincronização seguinte', () async {
    await AlertaInboxService.syncAlerts(alertas);
    await AlertaInboxService.dismissAlert(
        (await AlertaInboxService.loadInbox()).firstWhere((a) => a['id'] == 1));
    await AlertaInboxService.syncAlerts(alertas);
    await AlertaInboxService.captureNewAlerts(alertas);

    final ids = (await AlertaInboxService.loadInbox()).map((a) => a['id']);
    expect(ids, [2]);
  });

  test('limpar tudo esvazia a caixa e alerta novo ainda chega', () async {
    await AlertaInboxService.syncAlerts(alertas);
    await AlertaInboxService.clearInbox();
    await AlertaInboxService.syncAlerts([
      ...alertas,
      {'id': 3, 'titulo': 'Novo', 'mensagem': 'c'},
    ]);

    final ids = (await AlertaInboxService.loadInbox()).map((a) => a['id']);
    expect(ids, [3]);
  });
}
