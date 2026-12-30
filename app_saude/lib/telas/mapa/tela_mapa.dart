import 'dart:async';
import 'dart:math' as math;

import 'package:flutter/material.dart';
import 'package:flutter_map/flutter_map.dart';
import 'package:latlong2/latlong.dart';

import '../../servicos/location_service.dart';
import '../../servicos/public_api_service.dart';
import '../../servicos/regiao_base_service.dart';

double _activeValue(Map<String, dynamic> item) {
  double? toDouble(dynamic value) {
    if (value is num) return value.toDouble();
    if (value is String) {
      return double.tryParse(value.trim().replaceAll(',', '.'));
    }
    return null;
  }

  return toDouble(item['indice_ativo']) ??
      toDouble(item['active_cases']) ??
      toDouble(item['total_cases']) ??
      toDouble(item['total']) ??
      0.0;
}

double _rawValue(Map<String, dynamic> item) {
  double? toDouble(dynamic value) {
    if (value is num) return value.toDouble();
    if (value is String) {
      return double.tryParse(value.trim().replaceAll(',', '.'));
    }
    return null;
  }

  return toDouble(item['total_registros_30d']) ??
      toDouble(item['raw_total_cases']) ??
      toDouble(item['raw_total']) ??
      toDouble(item['total']) ??
      _activeValue(item);
}

// "Casos ativos" exibido = índice temporal ponderado ARREDONDADO p/ inteiro.
// Decai sozinho conforme o foco envelhece (o "diminuindo até sumir"): 2 → 1 → 0.
// Um foco AINDA plotado nunca mostra 0 (piso 1); ele some do mapa quando sai da
// janela de 30 dias. Em escala (milhares) o round é transparente: round(3000)=3000.
int _displayCasos(Map<String, dynamic> item) {
  final valor = _activeValue(item).round();
  return valor < 1 ? 1 : valor;
}

class TelaMapa extends StatefulWidget {
  const TelaMapa({super.key});

  @override
  State<TelaMapa> createState() => _TelaMapaState();
}

class _TelaMapaState extends State<TelaMapa> with WidgetsBindingObserver {
  final MapController _mapController = MapController();
  List<Map<String, dynamic>> hotspots = const [];
  Map<String, dynamic>? radarLocal;
  Map<String, dynamic>? radarAtual;
  Map<String, dynamic>? regiaoBase;
  LocationSnapshot? localizacaoAtual;
  List<dynamic> alertasPublicos = const [];
  String modoMonitoramento = 'atual';
  bool loading = true;
  bool locating = false;
  bool radarExpanded = false;
  String? notice;
  bool _refreshingInBackground = false;
  double _currentZoom = 4.2;
  // 'rua' = OpenStreetMap | 'satelite' = ESRI World Imagery
  String _tipoMapa = 'rua';
  Timer? _autoRefreshTimer;
  // Mesmo intervalo do painel do gestor (setInterval(loadPanorama, 30000)
  // em dashboard_governo.html) — mantém o mapa do app tão atualizado quanto
  // o painel, sem depender do usuário puxar pra atualizar manualmente.
  static const _autoRefreshInterval = Duration(seconds: 30);

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
    _load();
    _autoRefreshTimer = Timer.periodic(
      _autoRefreshInterval,
      (_) => _refreshOnResume(),
    );
  }

  @override
  void dispose() {
    _autoRefreshTimer?.cancel();
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    if (state == AppLifecycleState.resumed) {
      _refreshOnResume();
    }
  }

  Future<void> _refreshOnResume() async {
    if (_refreshingInBackground || !mounted) {
      return;
    }
    _refreshingInBackground = true;
    try {
      await _load();
    } finally {
      _refreshingInBackground = false;
    }
  }

  Future<Map<String, dynamic>> _resolverRadarPreferido({
    required String modo,
    required Map<String, dynamic> radarAtual,
    required Map<String, dynamic>? base,
  }) async {
    final localAtual = radarAtual['local'] as Map<String, dynamic>? ?? {};
    final cidade = modo == 'base'
        ? (base?['cidade'] ?? localAtual['cidade'])?.toString()
        : localAtual['cidade']?.toString();
    final estado = modo == 'base'
        ? (base?['estado'] ?? localAtual['estado'])?.toString()
        : localAtual['estado']?.toString();
    final bairro = modo == 'base'
        ? (base?['bairro'] ?? localAtual['bairro'])?.toString()
        : localAtual['bairro']?.toString();

    try {
      return await PublicApiService.fetchRadarLocal(
          cidade: cidade, estado: estado, bairro: bairro);
    } catch (_) {
      return radarAtual;
    }
  }

  String? _cleanLocationValue(dynamic value) {
    final text = value?.toString().trim();
    return text == null || text.isEmpty ? null : text;
  }

  bool _hasBaseRegion(Map<String, dynamic>? base) {
    return _cleanLocationValue(base?['cidade']) != null &&
        _cleanLocationValue(base?['estado']) != null;
  }

  Future<List<dynamic>> _carregarMapaTerritorial(
      Map<String, dynamic> local) async {
    final estado = _cleanLocationValue(local['estado']);

    // Mostrar TODO o estado de origem (todos os municipios e bairros com foco),
    // nao apenas o bairro do usuario. O backend agrega por (cidade, estado,
    // bairro), entao filtrar somente por estado retorna o estado inteiro,
    // por municipio. O radar local (painel) continua sendo do bairro/cidade.
    if (estado != null) {
      final mapaEstado = await PublicApiService.fetchMapa(estado: estado);
      if (mapaEstado.isNotEmpty) {
        return mapaEstado;
      }
    }

    // Sem estado resolvido (ou estado ainda sem focos): mapa publico nacional.
    return PublicApiService.fetchMapa();
  }

  Future<void> _load() async {
    setState(() {
      loading = true;
      notice = null;
    });
    try {
      final modoSalvo = await RegiaoBaseService.obterModoMonitoramento();
      final base = await RegiaoBaseService.obterRegiaoBase();
      final location = await LocationService.getBestEffortLocation(
        fallbackRegion: base,
      );
      final temGpsAtual = location.source == 'current';
      final radarAtual = await PublicApiService.fetchRadarLocal(
        latitude: location.latitude,
        longitude: location.longitude,
      );
      if (temGpsAtual) {
        await RegiaoBaseService.registrarObservacao(
          local: radarAtual['local'] as Map<String, dynamic>? ?? {},
          latitude: location.latitude,
          longitude: location.longitude,
        );
      }
      final updatedBase = await RegiaoBaseService.obterRegiaoBase();
      final temBase = _hasBaseRegion(updatedBase);
      final modo = ((modoSalvo == 'atual' && temGpsAtual) || !temBase)
          ? 'atual'
          : 'base';
      if (modo != modoSalvo) {
        await RegiaoBaseService.salvarModoMonitoramento(modo);
      }
      final radarPreferido = await _resolverRadarPreferido(
        modo: modo,
        radarAtual: radarAtual,
        base: updatedBase,
      );
      final localPreferido =
          radarPreferido['local'] as Map<String, dynamic>? ?? {};
      final mapaFuture = _carregarMapaTerritorial(localPreferido);
      final alertasFuture = PublicApiService.fetchAlertas(
        cidade: localPreferido['cidade']?.toString(),
        estado: localPreferido['estado']?.toString(),
        bairro: localPreferido['bairro']?.toString(),
      ).catchError((_) => <dynamic>[]);
      List<dynamic> mapa;
      List<dynamic> alertas;
      try {
        mapa = await mapaFuture;
      } catch (_) {
        mapa = const [];
      }
      try {
        alertas = await alertasFuture;
        if (alertas.isEmpty) {
          alertas = await PublicApiService.fetchAlertas();
        }
      } catch (_) {
        alertas = const [];
      }

      if (!mounted) {
        return;
      }
      final mapaSeguro = _sanitizeHotspots(mapa);
      setState(() {
        hotspots = mapaSeguro;
        radarLocal = radarPreferido;
        this.radarAtual = radarAtual;
        regiaoBase = updatedBase;
        localizacaoAtual = modo == 'atual' && temGpsAtual ? location : null;
        alertasPublicos = alertas;
        modoMonitoramento = modo;
        loading = false;
        notice = mapaSeguro.isEmpty
            ? 'Ainda não há focos públicos recentes neste território.'
            : null;
      });
      _syncMapCamera();
    } catch (err) {
      if (!mounted) {
        return;
      }
      final fallback = await _carregarMapaBasico();
      setState(() {
        hotspots = _sanitizeHotspots(fallback);
        radarLocal = null;
        radarAtual = null;
        regiaoBase = null;
        localizacaoAtual = null;
        alertasPublicos = const [];
        notice =
            'Não foi possível atualizar o radar local agora. O mapa público continua disponível para consulta.';
        loading = false;
      });
      _syncMapCamera();
    }
  }

  Future<List<dynamic>> _carregarMapaBasico() async {
    try {
      return await PublicApiService.fetchMapa();
    } catch (_) {
      return const [];
    }
  }

  double? _toDouble(dynamic value) {
    if (value is num) return value.toDouble();
    if (value is String) {
      return double.tryParse(value.trim().replaceAll(',', '.'));
    }
    return null;
  }

  List<Map<String, dynamic>> _sanitizeHotspots(List<dynamic> rawHotspots) {
    final safe = <Map<String, dynamic>>[];
    for (final raw in rawHotspots) {
      if (raw is! Map) continue;
      final item = Map<String, dynamic>.from(raw);
      final latitude = _toDouble(item['latitude']);
      final longitude = _toDouble(item['longitude']);
      if (latitude == null || longitude == null) continue;
      if (latitude < -90 ||
          latitude > 90 ||
          longitude < -180 ||
          longitude > 180) {
        continue;
      }
      item['latitude'] = latitude;
      item['longitude'] = longitude;
      safe.add(item);
    }
    return safe;
  }

  LatLng? _centerFromHotspots() {
    if (hotspots.isEmpty) {
      return null;
    }
    var latitude = 0.0;
    var longitude = 0.0;
    for (final item in hotspots) {
      latitude += item['latitude'] as double;
      longitude += item['longitude'] as double;
    }
    return LatLng(latitude / hotspots.length, longitude / hotspots.length);
  }

  LatLng _cameraCenter() {
    final regiaoLatitude = _toDouble(regiaoBase?['latitude']);
    final regiaoLongitude = _toDouble(regiaoBase?['longitude']);
    final hotspotCenter = _centerFromHotspots();

    if (localizacaoAtual != null) {
      return LatLng(localizacaoAtual!.latitude, localizacaoAtual!.longitude);
    }
    if (hotspotCenter != null) {
      return hotspotCenter;
    }
    if (regiaoLatitude != null && regiaoLongitude != null) {
      return LatLng(regiaoLatitude, regiaoLongitude);
    }
    return const LatLng(-14.235, -51.9253);
  }

  double _cameraZoom() {
    if (hotspots.length > 1) {
      return 6.6;
    }
    if (localizacaoAtual != null) {
      return 12.2;
    }
    if (regiaoBase != null) {
      return 10.2;
    }
    return 4.8;
  }

  void _syncMapCamera() {
    if (!mounted) {
      return;
    }
    WidgetsBinding.instance.addPostFrameCallback((_) {
      if (!mounted) {
        return;
      }
      final zoom = _cameraZoom();
      if (mounted) {
        setState(() => _currentZoom = zoom);
      }
      _mapController.move(_cameraCenter(), zoom);
    });
  }

  double _circleRadius(double total) {
    final base = total <= 0 ? 0.0 : math.sqrt(total);
    if (_currentZoom <= 5.8) {
      return (12 + base * 5.5).clamp(14, 54).toDouble();
    }
    if (_currentZoom <= 8.8) {
      return (20 + base * 6.6).clamp(24, 84).toDouble();
    }
    return (30 + base * 7.4).clamp(34, 128).toDouble();
  }

  double _markerSize() {
    if (_currentZoom <= 5.8) return 42;
    if (_currentZoom <= 8.8) return 58;
    return 104;
  }

  Future<void> _alterarModo(String modo) async {
    if (modoMonitoramento == modo) {
      return;
    }
    await RegiaoBaseService.salvarModoMonitoramento(modo);
    await _load();
  }

  Future<void> _centralizarMinhaLocalizacao() async {
    setState(() => locating = true);
    try {
      final location = await LocationService.getCurrentLocationForSubmission();
      final point = LatLng(location.latitude, location.longitude);
      if (!mounted) {
        return;
      }
      setState(() => localizacaoAtual = location);
      await RegiaoBaseService.salvarModoMonitoramento('atual');
      await _load();
      if (!mounted) {
        return;
      }
      _mapController.move(point, 16.2);
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('Localização atual centralizada no mapa.'),
          duration: Duration(seconds: 3),
        ),
      );
    } catch (_) {
      if (!mounted) {
        return;
      }
      final abrir = await showDialog<bool>(
            context: context,
            builder: (context) => AlertDialog(
              title: const Text('GPS indisponível'),
              content: const Text(
                'Não consegui acessar sua localização exata agora. No simulador do Xcode, configure uma localização em Debug > Simulate Location. No iPhone real, confira se a permissão de localização está ativa.',
              ),
              actions: [
                TextButton(
                  onPressed: () => Navigator.pop(context, false),
                  child: const Text('Fechar'),
                ),
                FilledButton(
                  onPressed: () => Navigator.pop(context, true),
                  child: const Text('Abrir ajustes'),
                ),
              ],
            ),
          ) ??
          false;
      if (abrir) {
        final abriu = await LocationService.abrirAjustesLocalizacao();
        if (!abriu && mounted) {
          ScaffoldMessenger.of(context).showSnackBar(
            const SnackBar(
              content: Text(
                'Abra Ajustes > SoloCRT Saúde > Localização e ative Localização Precisa.',
              ),
              duration: Duration(seconds: 5),
            ),
          );
        }
      }
    } finally {
      if (mounted) {
        setState(() => locating = false);
      }
    }
  }

  @override
  Widget build(BuildContext context) {
    final isNationalScale = _currentZoom <= 5.8;
    final isRegionalScale = _currentZoom <= 8.8;
    final center = _cameraCenter();
    final localAtual = radarAtual?['local'] as Map<String, dynamic>? ?? {};
    final estaForaDaBase = RegiaoBaseService.estaForaDaRegiaoBase(
      regiaoBase: regiaoBase,
      localAtual: localAtual,
    );
    final zoom = _cameraZoom();
    final userPoint = localizacaoAtual == null
        ? null
        : LatLng(localizacaoAtual!.latitude, localizacaoAtual!.longitude);
    final circles = hotspots.map((item) {
      final visual = _FocusVisual.fromItem(item);
      final total = _activeValue(item);
      return CircleMarker(
        point: LatLng(
          item['latitude'] as double,
          item['longitude'] as double,
        ),
        radius: _circleRadius(total),
        color: visual.color.withValues(alpha: isNationalScale ? 0.28 : 0.18),
        borderColor: visual.color.withValues(alpha: 0.52),
        borderStrokeWidth: isNationalScale ? 2.6 : 2,
      );
    }).toList();
    final markerSize = _markerSize();
    final markers = hotspots
        .map(
          (item) => Marker(
            width: markerSize,
            height: markerSize,
            point: LatLng(
              item['latitude'] as double,
              item['longitude'] as double,
            ),
            child: isNationalScale || isRegionalScale
                ? _CompactHotspotMarker(item: item)
                : _HotspotMarker(item: item),
          ),
        )
        .toList();
    if (userPoint != null) {
      markers.add(
        Marker(
          width: 92,
          height: 92,
          point: userPoint,
          child: const _UserLocationMarker(),
        ),
      );
    }

    return Scaffold(
      appBar: AppBar(
        title: const Text('Mapa de risco'),
        actions: [
          IconButton(
            tooltip: _tipoMapa == 'rua' ? 'Ver satélite' : 'Ver mapa de ruas',
            icon: Icon(
              _tipoMapa == 'rua' ? Icons.satellite_alt : Icons.map_outlined,
            ),
            onPressed: () => setState(
                () => _tipoMapa = _tipoMapa == 'rua' ? 'satelite' : 'rua'),
          ),
          IconButton(
            onPressed: _load,
            icon: const Icon(Icons.refresh),
          ),
        ],
      ),
      body: Stack(
        children: [
          Positioned.fill(
            child: FlutterMap(
              mapController: _mapController,
              options: MapOptions(
                initialCenter: center,
                initialZoom: zoom,
                minZoom: 3.2,
                maxZoom: 18.4,
                interactionOptions: const InteractionOptions(
                  flags: InteractiveFlag.all & ~InteractiveFlag.rotate,
                ),
                onPositionChanged: (camera, hasGesture) {
                  if (!hasGesture) return;
                  final nextZoom = camera.zoom;
                  if (nextZoom == null) return;
                  if ((nextZoom - _currentZoom).abs() < 0.25) return;
                  setState(() => _currentZoom = nextZoom);
                },
              ),
              children: [
                TileLayer(
                  urlTemplate: _tipoMapa == 'satelite'
                      ? 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}'
                      : 'https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
                  subdomains: _tipoMapa == 'satelite'
                      ? const []
                      : const ['a', 'b', 'c'],
                  userAgentPackageName: 'com.soluscrt.saude',
                  tileProvider: NetworkTileProvider(
                    headers: {
                      'User-Agent': 'SoloCRTSaude/1.0 (iOS; com.soluscrt.saude)',
                    },
                  ),
                  minNativeZoom: 2,
                  maxNativeZoom: 19,
                  evictErrorTileStrategy: EvictErrorTileStrategy.notVisible,
                ),
                CircleLayer(circles: circles),
                MarkerLayer(markers: markers),
              ],
            ),
          ),
          if (loading)
            const Center(
              child: CircularProgressIndicator(color: Color(0xFF39D0C3)),
            )
          else ...[
            Positioned(
              top: 10,
              left: 16,
              right: 16,
              child: _MapHeroPanel(
                radarLocal: radarLocal,
                hotspots: hotspots,
                modoMonitoramento: modoMonitoramento,
                onChangedModo: _alterarModo,
              ),
            ),
            if (notice != null)
              Positioned(
                top: 114,
                left: 16,
                right: 16,
                child: _NoticeCard(message: notice!),
              ),
            if (alertasPublicos.isNotEmpty)
              Positioned(
                top: notice == null ? 114 : 196,
                left: 16,
                right: 16,
                child: _MapAlertBanner(
                  alerta: Map<String, dynamic>.from(
                    alertasPublicos.first as Map,
                  ),
                ),
              ),
            Positioned(
              top: alertasPublicos.isNotEmpty || notice != null ? 198 : 116,
              right: 16,
              child: _LocateButton(
                loading: locating,
                onPressed: _centralizarMinhaLocalizacao,
              ),
            ),
            if (radarLocal != null)
              Positioned(
                left: 12,
                right: 12,
                bottom: 12,
                child: _CollapsibleRadarSheet(
                  radarLocal: radarLocal!,
                  regiaoBase: regiaoBase,
                  localAtual: localAtual,
                  modoMonitoramento: modoMonitoramento,
                  estaForaDaBase: estaForaDaBase,
                  expanded: radarExpanded,
                  onToggle: () {
                    setState(() => radarExpanded = !radarExpanded);
                  },
                  onChangedModo: _alterarModo,
                  maxExpandedHeight: MediaQuery.of(context).size.height * 0.34,
                ),
              ),
          ],
        ],
      ),
    );
  }
}

class _MapHeroPanel extends StatelessWidget {
  const _MapHeroPanel({
    required this.radarLocal,
    required this.hotspots,
    required this.modoMonitoramento,
    required this.onChangedModo,
  });

  final Map<String, dynamic>? radarLocal;
  final List<Map<String, dynamic>> hotspots;
  final String modoMonitoramento;
  final ValueChanged<String> onChangedModo;

  @override
  Widget build(BuildContext context) {
    final local = radarLocal?['local'] as Map<String, dynamic>? ?? {};
    final radar = radarLocal?['radar'] as Map<String, dynamic>? ?? {};
    final doencas = radarLocal?['doencas'] as List<dynamic>? ?? [];
    final principal = doencas.isNotEmpty
        ? (doencas.first as Map)['grupo']?.toString() ?? 'Monitoramento'
        : 'Monitoramento';
    final focosAtivos =
        hotspots.fold<double>(0, (sum, item) => sum + _activeValue(item));
    return Container(
      padding: const EdgeInsets.fromLTRB(14, 12, 14, 12),
      decoration: BoxDecoration(
        color: const Color(0xF5FFFFFF),
        borderRadius: BorderRadius.circular(24),
        border: Border.all(color: const Color(0x5539D0C3)),
        boxShadow: const [
          BoxShadow(
            color: Color(0x33000000),
            blurRadius: 20,
            offset: Offset(0, 10),
          ),
        ],
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        mainAxisSize: MainAxisSize.min,
        children: [
          Row(
            children: [
              Container(
                width: 40,
                height: 40,
                decoration: BoxDecoration(
                  borderRadius: BorderRadius.circular(14),
                  gradient: const LinearGradient(
                    colors: [Color(0xFF39D0C3), Color(0xFF0B6B8A)],
                  ),
                ),
                child: const Icon(Icons.radar, color: Colors.white),
              ),
              const SizedBox(width: 12),
              Expanded(
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.start,
                  children: [
                    const Text(
                      'Radar epidemiológico vivo',
                      style: TextStyle(
                        color: Color(0xFF082033),
                        fontWeight: FontWeight.w900,
                        fontSize: 16,
                      ),
                    ),
                    const SizedBox(height: 3),
                    Text(
                      '${local['cidade'] ?? 'Brasil'} / ${local['estado'] ?? 'BR'}',
                      style: const TextStyle(color: Color(0xFF436170)),
                    ),
                  ],
                ),
              ),
              Text(
                focosAtivos.toStringAsFixed(focosAtivos >= 100 ? 0 : 1),
                style: const TextStyle(
                  color: Color(0xFFE85F18),
                  fontSize: 24,
                  fontWeight: FontWeight.w900,
                ),
              ),
            ],
          ),
          const SizedBox(height: 8),
          SegmentedButton<String>(
            showSelectedIcon: false,
            segments: const [
              ButtonSegment<String>(value: 'base', label: Text('Minha base')),
              ButtonSegment<String>(value: 'atual', label: Text('Onde estou')),
            ],
            selected: {modoMonitoramento},
            onSelectionChanged: (values) => onChangedModo(values.first),
          ),
          const SizedBox(height: 8),
          Text(
            '$principal | nível ${radar['nivel']?.toString() ?? 'baixo'} | ${radar['registros_7d'] ?? 0} sinais em 7 dias | ${focosAtivos.toStringAsFixed(0)} focos ativos',
            maxLines: 1,
            overflow: TextOverflow.ellipsis,
            style: const TextStyle(
              color: Color(0xFF436170),
              fontWeight: FontWeight.w700,
            ),
          ),
        ],
      ),
    );
  }
}

class _LocateButton extends StatelessWidget {
  const _LocateButton({required this.loading, required this.onPressed});

  final bool loading;
  final VoidCallback onPressed;

  @override
  Widget build(BuildContext context) {
    return Material(
      color: const Color(0xF7FFFFFF),
      shape: const CircleBorder(),
      elevation: 8,
      shadowColor: const Color(0x33000000),
      child: InkWell(
        customBorder: const CircleBorder(),
        onTap: loading ? null : onPressed,
        child: SizedBox(
          width: 54,
          height: 54,
          child: Center(
            child: loading
                ? const SizedBox(
                    width: 20,
                    height: 20,
                    child: CircularProgressIndicator(strokeWidth: 2.4),
                  )
                : const Icon(
                    Icons.my_location,
                    color: Color(0xFF0B6B8A),
                    size: 27,
                  ),
          ),
        ),
      ),
    );
  }
}

class _UserLocationMarker extends StatelessWidget {
  const _UserLocationMarker();

  @override
  Widget build(BuildContext context) {
    return Stack(
      alignment: Alignment.center,
      children: [
        Container(
          width: 70,
          height: 70,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            color: const Color(0xFF1A73E8).withValues(alpha: 0.16),
          ),
        ),
        Container(
          width: 34,
          height: 34,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            color: const Color(0xFF1A73E8).withValues(alpha: 0.28),
          ),
        ),
        Container(
          width: 20,
          height: 20,
          decoration: BoxDecoration(
            shape: BoxShape.circle,
            color: const Color(0xFF1A73E8),
            border: Border.all(color: Colors.white, width: 4),
            boxShadow: const [
              BoxShadow(
                color: Color(0x55000000),
                blurRadius: 12,
                offset: Offset(0, 4),
              ),
            ],
          ),
        ),
      ],
    );
  }
}

class _NoticeCard extends StatelessWidget {
  const _NoticeCard({required this.message});

  final String message;

  @override
  Widget build(BuildContext context) {
    return Card(
      child: Padding(
        padding: const EdgeInsets.all(14),
        child: Row(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            const Icon(Icons.info_outline, color: Color(0xFF39D0C3)),
            const SizedBox(width: 10),
            Expanded(
              child: Text(
                message,
                style: const TextStyle(color: Color(0xFFBEE9FF), height: 1.35),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _MapAlertBanner extends StatelessWidget {
  const _MapAlertBanner({required this.alerta});

  final Map<String, dynamic> alerta;

  @override
  Widget build(BuildContext context) {
    final recorte = [
      alerta['bairro']?.toString(),
      alerta['cidade']?.toString(),
      alerta['estado']?.toString(),
    ].where((item) => item != null && item.isNotEmpty).join(' / ');

    return InkWell(
      borderRadius: BorderRadius.circular(22),
      onTap: () {
        showModalBottomSheet<void>(
          context: context,
          backgroundColor: const Color(0xFF0B2333),
          builder: (context) => Padding(
            padding: const EdgeInsets.all(22),
            child: Column(
              mainAxisSize: MainAxisSize.min,
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                const Text(
                  'Comunicado governamental',
                  style: TextStyle(color: Color(0xFFFFD166), fontSize: 13),
                ),
                const SizedBox(height: 8),
                Text(
                  alerta['titulo']?.toString() ?? 'Alerta público',
                  style: const TextStyle(
                    color: Colors.white,
                    fontSize: 20,
                    fontWeight: FontWeight.w800,
                  ),
                ),
                const SizedBox(height: 10),
                Text(
                  alerta['mensagem']?.toString() ?? '',
                  style: const TextStyle(
                    color: Color(0xFFBEE9FF),
                    height: 1.45,
                  ),
                ),
                if (recorte.isNotEmpty) ...[
                  const SizedBox(height: 10),
                  Text(
                    'Recorte: $recorte',
                    style: const TextStyle(
                      color: Color(0xFFFFD166),
                      fontWeight: FontWeight.w700,
                    ),
                  ),
                ],
              ],
            ),
          ),
        );
      },
      child: Container(
        padding: const EdgeInsets.all(14),
        decoration: BoxDecoration(
          color: const Color(0xFF3B2A12),
          borderRadius: BorderRadius.circular(22),
          border:
              Border.all(color: const Color(0xFFFFD166).withValues(alpha: 0.5)),
        ),
        child: Row(
          children: [
            const Icon(Icons.campaign_outlined, color: Color(0xFFFFD166)),
            const SizedBox(width: 10),
            Expanded(
              child: Text(
                alerta['titulo']?.toString() ?? 'Comunicado do governo',
                style: const TextStyle(
                  color: Colors.white,
                  fontWeight: FontWeight.w700,
                ),
              ),
            ),
          ],
        ),
      ),
    );
  }
}

class _RadarCard extends StatelessWidget {
  const _RadarCard({
    required this.radarLocal,
    required this.regiaoBase,
    required this.localAtual,
    required this.modoMonitoramento,
    required this.estaForaDaBase,
    required this.onChangedModo,
    this.compactHeader = false,
  });

  final Map<String, dynamic> radarLocal;
  final Map<String, dynamic>? regiaoBase;
  final Map<String, dynamic> localAtual;
  final String modoMonitoramento;
  final bool estaForaDaBase;
  final ValueChanged<String> onChangedModo;
  final bool compactHeader;

  @override
  Widget build(BuildContext context) {
    final local = radarLocal['local'] as Map<String, dynamic>? ?? {};
    final radar = radarLocal['radar'] as Map<String, dynamic>? ?? {};
    final doencas = radarLocal['doencas'] as List<dynamic>? ?? [];
    final semaforo = radarLocal['semaforo'] as Map<String, dynamic>? ?? {};
    final alerta = radarLocal['alerta_publico'] as Map<String, dynamic>? ?? {};
    final orientacao =
        radarLocal['orientacao_publica'] as Map<String, dynamic>? ?? {};
    final corHex = semaforo['cor']?.toString() ?? '#1DD1A1';
    final _hex = corHex.startsWith('#') && corHex.length == 7 ? corHex.substring(1) : '1DD1A1';
    final cor = Color((int.tryParse(_hex, radix: 16) ?? 0x1DD1A1) + 0xFF000000);

    return Card(
      child: Padding(
        padding: const EdgeInsets.all(16),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.start,
          children: [
            if (!compactHeader) ...[
              Text(
                '${local['cidade'] ?? 'Cidade'} / ${local['estado'] ?? 'UF'}',
                style: const TextStyle(
                  color: Colors.white,
                  fontSize: 18,
                  fontWeight: FontWeight.w700,
                ),
              ),
              const SizedBox(height: 6),
            ],
            if (regiaoBase != null)
              Padding(
                padding: const EdgeInsets.only(bottom: 8),
                child: Text(
                  'Região-base aprendida: ${regiaoBase!['bairro'] ?? 'Base'} • ${regiaoBase!['cidade']} / ${regiaoBase!['estado']}',
                  style: const TextStyle(color: Color(0xFF9CC4DB)),
                ),
              ),
            if (localAtual.isNotEmpty)
              Padding(
                padding: const EdgeInsets.only(bottom: 8),
                child: Text(
                  'Local atual: ${localAtual['bairro'] ?? 'Atual'} • ${localAtual['cidade']} / ${localAtual['estado']}',
                  style: const TextStyle(color: Color(0xFF9CC4DB)),
                ),
              ),
            SegmentedButton<String>(
              showSelectedIcon: false,
              segments: const [
                ButtonSegment<String>(value: 'base', label: Text('Minha base')),
                ButtonSegment<String>(
                    value: 'atual', label: Text('Onde estou')),
              ],
              selected: {modoMonitoramento},
              onSelectionChanged: (values) => onChangedModo(values.first),
            ),
            if (estaForaDaBase) ...[
              const SizedBox(height: 10),
              const Text(
                'Você está fora da sua região-base. Alterne para acompanhar sua base principal ou o território atual.',
                style: TextStyle(color: Color(0xFF9CC4DB), height: 1.35),
              ),
            ],
            const SizedBox(height: 10),
            Row(
              children: [
                Container(
                  width: 14,
                  height: 14,
                  decoration: BoxDecoration(color: cor, shape: BoxShape.circle),
                ),
                const SizedBox(width: 8),
                Text(
                  'Faixa ${semaforo['faixa'] ?? 'Verde'}',
                  style: const TextStyle(
                      color: Colors.white, fontWeight: FontWeight.w700),
                ),
              ],
            ),
            const SizedBox(height: 8),
            Text(
              'Nível ${radar['nivel'] ?? 'baixo'} | ${radar['registros_7d'] ?? 0} registros em 7 dias | índice ativo 30d ${radar['indice_ativo_30d'] ?? radar['indice_ativo_7d'] ?? 0} | crescimento ${radar['crescimento_7d'] ?? 0}%',
              style: const TextStyle(color: Color(0xFF97BDD2)),
            ),
            const SizedBox(height: 12),
            Wrap(
              spacing: 8,
              runSpacing: 8,
              children: doencas.take(4).map((item) {
                final data = item as Map<String, dynamic>;
                return Chip(
                  label: Text(
                    '${data['grupo']} ${data['percentual']}%',
                    style: const TextStyle(color: Colors.white),
                  ),
                  backgroundColor: const Color(0xFF16394F),
                );
              }).toList(),
            ),
            const SizedBox(height: 12),
            Text(
              alerta['titulo']?.toString() ?? '',
              style: const TextStyle(
                  color: Colors.white, fontWeight: FontWeight.w700),
            ),
            const SizedBox(height: 4),
            Text(
              alerta['mensagem']?.toString() ?? '',
              style: const TextStyle(color: Color(0xFF9CC4DB), height: 1.4),
            ),
            const SizedBox(height: 10),
            Text(
              orientacao['titulo']?.toString() ?? '',
              style: const TextStyle(
                  color: Color(0xFF39D0C3), fontWeight: FontWeight.w700),
            ),
          ],
        ),
      ),
    );
  }
}

class _CollapsibleRadarSheet extends StatelessWidget {
  const _CollapsibleRadarSheet({
    required this.radarLocal,
    required this.regiaoBase,
    required this.localAtual,
    required this.modoMonitoramento,
    required this.estaForaDaBase,
    required this.expanded,
    required this.onToggle,
    required this.onChangedModo,
    required this.maxExpandedHeight,
  });

  final Map<String, dynamic> radarLocal;
  final Map<String, dynamic>? regiaoBase;
  final Map<String, dynamic> localAtual;
  final String modoMonitoramento;
  final bool estaForaDaBase;
  final bool expanded;
  final VoidCallback onToggle;
  final ValueChanged<String> onChangedModo;
  final double maxExpandedHeight;

  @override
  Widget build(BuildContext context) {
    final local = radarLocal['local'] as Map<String, dynamic>? ?? {};
    final radar = radarLocal['radar'] as Map<String, dynamic>? ?? {};
    final semaforo = radarLocal['semaforo'] as Map<String, dynamic>? ?? {};
    final cidade = local['cidade']?.toString() ?? 'Cidade';
    final estado = local['estado']?.toString() ?? 'UF';
    final faixa = semaforo['faixa']?.toString() ?? 'Verde';

    return AnimatedContainer(
      duration: const Duration(milliseconds: 240),
      curve: Curves.easeOutCubic,
      child: Card(
        child: Column(
          mainAxisSize: MainAxisSize.min,
          children: [
            InkWell(
              borderRadius: const BorderRadius.vertical(
                top: Radius.circular(28),
                bottom: Radius.circular(28),
              ),
              onTap: onToggle,
              child: Padding(
                padding: const EdgeInsets.fromLTRB(16, 14, 16, 14),
                child: Row(
                  children: [
                    Expanded(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.start,
                        children: [
                          Text(
                            '$cidade / $estado',
                            style: const TextStyle(
                              color: Colors.white,
                              fontSize: 18,
                              fontWeight: FontWeight.w800,
                            ),
                          ),
                          const SizedBox(height: 6),
                          Text(
                            'Faixa $faixa | ${radar['registros_7d'] ?? 0} registros em 7 dias',
                            maxLines: 1,
                            overflow: TextOverflow.ellipsis,
                            style: const TextStyle(
                              color: Color(0xFF9CC4DB),
                              fontWeight: FontWeight.w600,
                            ),
                          ),
                        ],
                      ),
                    ),
                    const SizedBox(width: 10),
                    Container(
                      width: 42,
                      height: 42,
                      decoration: BoxDecoration(
                        color: const Color(0xFF16394F),
                        borderRadius: BorderRadius.circular(14),
                      ),
                      child: Icon(
                        expanded
                            ? Icons.keyboard_arrow_down_rounded
                            : Icons.keyboard_arrow_up_rounded,
                        color: const Color(0xFF39D0C3),
                        size: 30,
                      ),
                    ),
                  ],
                ),
              ),
            ),
            AnimatedCrossFade(
              duration: const Duration(milliseconds: 240),
              crossFadeState: expanded
                  ? CrossFadeState.showFirst
                  : CrossFadeState.showSecond,
              firstChild: ConstrainedBox(
                constraints: BoxConstraints(maxHeight: maxExpandedHeight),
                child: SingleChildScrollView(
                  padding: const EdgeInsets.fromLTRB(16, 0, 16, 16),
                  child: _RadarCard(
                    radarLocal: radarLocal,
                    regiaoBase: regiaoBase,
                    localAtual: localAtual,
                    modoMonitoramento: modoMonitoramento,
                    estaForaDaBase: estaForaDaBase,
                    onChangedModo: onChangedModo,
                    compactHeader: true,
                  ),
                ),
              ),
              secondChild: const SizedBox.shrink(),
            ),
          ],
        ),
      ),
    );
  }
}

class _CompactHotspotMarker extends StatelessWidget {
  const _CompactHotspotMarker({required this.item});

  final Map<String, dynamic> item;

  @override
  Widget build(BuildContext context) {
    final visual = _FocusVisual.fromItem(item);
    return Tooltip(
      message:
          '${item['cidade'] ?? 'Região'} / ${item['estado'] ?? 'BR'} | foco ativo ${_displayCasos(item)}',
      child: Container(
        decoration: BoxDecoration(
          shape: BoxShape.circle,
          color: const Color(0xEEFFFFFF),
          border: Border.all(color: visual.color, width: 3),
          boxShadow: [
            BoxShadow(
              color: visual.color.withValues(alpha: 0.42),
              blurRadius: 16,
              spreadRadius: 2,
            ),
          ],
        ),
        child: Center(
          child: Icon(
            visual.icon,
            color: visual.color,
            size: 22,
          ),
        ),
      ),
    );
  }
}

class _HotspotMarker extends StatelessWidget {
  const _HotspotMarker({required this.item});

  final Map<String, dynamic> item;

  @override
  Widget build(BuildContext context) {
    final visual = _FocusVisual.fromItem(item);
    return GestureDetector(
      onTap: () {
        showModalBottomSheet<void>(
          context: context,
          backgroundColor: const Color(0xFF0B2333),
          builder: (context) {
            return Padding(
              padding: const EdgeInsets.all(20),
              child: Column(
                mainAxisSize: MainAxisSize.min,
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    '${item['bairro'] ?? 'Bairro'} - ${item['cidade']} / ${item['estado']}',
                    style: const TextStyle(
                      color: Colors.white,
                      fontSize: 18,
                      fontWeight: FontWeight.w700,
                    ),
                  ),
                  const SizedBox(height: 10),
                  Text(
                    'Foco ativo: ${_displayCasos(item)} | Registros 30d: ${_rawValue(item).toStringAsFixed(0)}',
                    style: const TextStyle(color: Color(0xFF9CC4DB)),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    'Faixa ${((item['semaforo'] as Map<String, dynamic>?)?['faixa'] ?? 'Verde')}',
                    style: const TextStyle(color: Color(0xFF9CC4DB)),
                  ),
                  const SizedBox(height: 4),
                  Text(
                    'Doença provável: ${item['doenca_dominante'] ?? item['grupo_dominante'] ?? 'Monitoramento geral'}',
                    style: const TextStyle(color: Color(0xFF9CC4DB)),
                  ),
                  if (item['perfil_sindromico'] != null) ...[
                    const SizedBox(height: 4),
                    Text(
                      'Perfil sindrômico: ${item['perfil_sindromico']}',
                      style: const TextStyle(color: Color(0xFF9CC4DB)),
                    ),
                  ],
                ],
              ),
            );
          },
        );
      },
      child: Column(
        mainAxisSize: MainAxisSize.min,
        children: [
          Container(
            width: 66,
            height: 66,
            decoration: BoxDecoration(
              shape: BoxShape.circle,
              color: Colors.white,
              border: Border.all(color: visual.color, width: 4),
              boxShadow: [
                BoxShadow(
                  color: visual.color.withValues(alpha: 0.55),
                  blurRadius: 28,
                  spreadRadius: 5,
                ),
                const BoxShadow(
                  color: Color(0x55000000),
                  blurRadius: 16,
                  offset: Offset(0, 8),
                ),
              ],
            ),
            child: Stack(
              clipBehavior: Clip.none,
              alignment: Alignment.center,
              children: [
                Positioned(
                  bottom: -12,
                  child: Transform.rotate(
                    angle: 0.785,
                    child: Container(
                      width: 20,
                      height: 20,
                      decoration: BoxDecoration(
                        color: visual.color,
                        borderRadius: BorderRadius.circular(4),
                      ),
                    ),
                  ),
                ),
                Positioned(
                  top: 9,
                  child: Icon(visual.icon, color: visual.color, size: 31),
                ),
                Positioned(
                  bottom: 8,
                  child: Text(
                    visual.shortLabel,
                    style: TextStyle(
                      color: Color.lerp(visual.color, Colors.black, 0.2),
                      fontSize: 10,
                      fontWeight: FontWeight.w900,
                      letterSpacing: 0.4,
                    ),
                  ),
                ),
              ],
            ),
          ),
          const SizedBox(height: 4),
          Container(
            padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 4),
            decoration: BoxDecoration(
              color: const Color(0xEE04131F),
              borderRadius: BorderRadius.circular(12),
              border: Border.all(color: Colors.white.withValues(alpha: 0.18)),
            ),
            child: Text(
              '${visual.label} casos',
              style: const TextStyle(
                color: Colors.white,
                fontWeight: FontWeight.w700,
                fontSize: 11,
              ),
            ),
          ),
        ],
      ),
    );
  }
}

class _FocusVisual {
  const _FocusVisual({
    required this.icon,
    required this.color,
    required this.label,
    required this.shortLabel,
  });

  final IconData icon;
  final Color color;
  final String label;
  final String shortLabel;

  static _FocusVisual fromItem(Map<String, dynamic> item) {
    final grupo = (item['doenca_dominante'] ?? item['grupo_dominante'] ?? '')
        .toString()
        .toLowerCase();
    final faixa = ((item['semaforo'] as Map<String, dynamic>?)?['faixa'] ?? '')
        .toString()
        .toLowerCase();
    final indice = _safeDisplayIndex(item);
    final icon = switch (grupo) {
      String value when value.contains('covid') => Icons.coronavirus,
      String value when value.contains('febre amarela') => Icons.vaccines,
      String value when value.contains('leptos') => Icons.water_drop,
      String value when value.contains('malaria') => Icons.bug_report,
      String value when value.contains('sarampo') => Icons.masks,
      String value when value.contains('mening') => Icons.emergency,
      String value when value.contains('hanta') => Icons.air,
      String value when value.contains('bronq') => Icons.air,
      String value when value.contains('resp') || value.contains('gripe') =>
        Icons.air,
      String value when value.contains('resfri') => Icons.air,
      String value
          when value.contains('arb') ||
              value.contains('deng') ||
              value.contains('zika') ||
              value.contains('chik') =>
        Icons.bug_report,
      String value when value.contains('gastro') ||
          value.contains('gastroint') ||
          value.contains('diarr') =>
        Icons.sick,
      String value when value.contains('hepat') => Icons.medication_liquid,
      String value when value.contains('virose') => Icons.healing,
      String value when value.contains('alert') => Icons.emergency,
      String value when value.contains('leve') => Icons.healing,
      _ => Icons.biotech,
    };
    final shortLabel = switch (grupo) {
      String value when value.contains('covid') => 'COVID',
      String value when value.contains('febre amarela') => 'FAM',
      String value when value.contains('leptos') => 'LEP',
      String value when value.contains('malaria') => 'MAL',
      String value when value.contains('sarampo') => 'SAR',
      String value when value.contains('mening') => 'MEN',
      String value when value.contains('hanta') => 'HAN',
      String value when value.contains('gripe') => 'GRIPE',
      String value when value.contains('bronq') => 'BRON',
      String value when value.contains('resfri') => 'RESF',
      String value when value.contains('resp') => 'RESP',
      String value when value.contains('deng') => 'DENG',
      String value when value.contains('zika') => 'ZIKA',
      String value when value.contains('chik') => 'CHIK',
      String value when value.contains('arb') => 'ARBO',
      String value when value.contains('gastro') ||
          value.contains('gastroint') ||
          value.contains('diarr') =>
        'GAST',
      String value when value.contains('hepat') => 'HEP',
      String value when value.contains('virose') => 'VIRO',
      String value when value.contains('leve') => 'LEVE',
      _ => 'CASO',
    };
    final color = switch (faixa) {
      String value when value.contains('vermel') => const Color(0xFFE94747),
      String value when value.contains('laranja') => const Color(0xFFFF8A3D),
      String value when value.contains('amarel') => const Color(0xFFFFC857),
      _ => const Color(0xFF28C7B7),
    };
    return _FocusVisual(
      icon: icon,
      color: color,
      label: indice,
      shortLabel: shortLabel,
    );
  }

  static String _safeDisplayIndex(Map<String, dynamic> item) {
    // "Casos ativos" = índice ponderado que DECAI, arredondado p/ inteiro.
    // Sem sinal novo o foco cai 2 → 1 → 0 e some do mapa (janela de 30 dias).
    // Número inteiro (nunca "0,7") e piso 1 p/ foco ainda visível.
    return _displayCasos(item).toString();
  }
}
