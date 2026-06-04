import io
from django.http import HttpResponse
from django.db.models import Prefetch, Q
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, Fill, PatternFill, Alignment, Border, Side
from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.filters import SearchFilter
from django_filters.rest_framework import DjangoFilterBackend
from django.utils import timezone
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import cm
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, PageBreak

from apps.formularios.services import get_campos_formulario
from .excel_import import run_excel_import
from .models import Cliente, FormularioCliente, HistorialEstadoVenta, ClienteEmpresa
from .serializers import (
    ClienteSerializer,
    ClienteCreateSerializer,
    ClienteDetalleSerializer,
    ClienteUpdateSerializer,
    ClienteAgregarProductoSerializer,
    ClienteEmpresaDetalleModalSerializer,
    ClienteActualizarProductoSerializer,
    _cambiar_estado_venta,
    _conteo_cups_cliente,
    _conteo_cups_cliente_empresa,
    _cups_valores_cliente,
    _cups_valores_cliente_empresa,
)
from .filters import ClienteFilter


def _estado_venta_cliente(cliente):
    """Estado a nivel cliente: prefiere historial legacy (sin producto); si no, el primer activo."""
    # Preferir legacy (cliente_empresa null) para no tomar el del último producto
    h_legacy = next(
        (x for x in cliente.historial_estados_venta.all() if x.cliente_empresa_id is None and x.activo),
        None,
    )
    if h_legacy:
        return h_legacy.estado or 'venta_iniciada'
    h = next((x for x in cliente.historial_estados_venta.all() if x.activo), None)
    return h.estado if h else 'venta_iniciada'


def _vendedor_nombre_cliente(cliente):
    from apps.persona.models import Vendedor
    r = cliente.respuestas_formulario.filter(nombre_campo__iexact='vendedor').first()
    if not r or not r.respuesta_campo:
        return None
    try:
        v = Vendedor.objects.filter(fecha_elimina__isnull=True).get(id=int(r.respuesta_campo))
        return v.nombre_completo
    except (ValueError, Vendedor.DoesNotExist):
        return r.respuesta_campo


def _empresa_servicio_producto_para_cliente(cliente):
    """
    Devuelve empresa_nombre, servicio_nombre, producto para un cliente (primera relación
    ClienteEmpresa o fallback desde cliente.servicio_id / cliente.producto). Útil para Excel.
    """
    from apps.servicio.models import Servicio
    # Prefetch ya trae cliente_empresas con estado='1' y select_related
    ce = next(iter(cliente.cliente_empresas.all()), None)
    if ce:
        return (
            (ce.empresa.nombre if ce.empresa else ''),
            (ce.servicio.nombre if ce.servicio else ''),
            ce.producto or '',
        )
    servicio = Servicio.objects.filter(id=cliente.servicio_id).select_related('empresa').first() if cliente.servicio_id else None
    empresa_nombre = servicio.empresa.nombre if servicio and servicio.empresa_id else ''
    servicio_nombre = servicio.nombre if servicio else ''
    producto = (cliente.producto or '').strip()
    return (empresa_nombre, servicio_nombre, producto)


def _formatear_estado_venta_legible(valor):
    """Estado de venta en formato legible para Excel (ej. Venta Iniciada, Completada)."""
    if not valor or not str(valor).strip():
        return ''
    v = str(valor).strip().lower().replace('-', ' ')
    mapeo = {
        'venta_iniciada': 'Venta Iniciada',
        'venta iniciada': 'Venta Iniciada',
        'completada': 'Completada',
        'pendiente': 'Pendiente',
        'cancelada': 'Cancelada',
        'en_proceso': 'En Proceso',
        'en proceso': 'En Proceso',
    }
    if v in mapeo:
        return mapeo[v]
    return ' '.join(p.capitalize() for p in v.split('_') if p)


def _productos_para_pdf(cliente):
    """
    Devuelve una lista de diccionarios con la información de cada producto del cliente
    para generar una página del PDF por cada uno. Cada ítem incluye solo datos de ESE producto:
    empresa/servicio/producto, vendedor, estado_venta y respuestas (filtradas por cliente_empresa_id).
    """
    from apps.servicio.models import Servicio
    empresas = list(cliente.cliente_empresas.all())
    if empresas:
        return [
            {
                'empresa_nombre': (ce.empresa.nombre if ce.empresa else '-'),
                'servicio_nombre': (ce.servicio.nombre if ce.servicio else '-'),
                'producto': ce.producto or '-',
                'tipo_cliente': ce.tipo_cliente or '-',
                'vendedor': _vendedor_por_producto(cliente, ce),
                'cerrador': _cerrador_por_producto(cliente, ce),
                'estado_venta': _estado_venta_por_producto(cliente, ce),
                'respuestas': list(
                    FormularioCliente.objects.filter(cliente_empresa_id=ce.id, estado='1')
                    .order_by('nombre_campo')
                ),
            }
            for ce in empresas
        ]
    # Cliente sin ClienteEmpresa (registro antiguo): un solo “producto” con servicio/producto del cliente
    servicio = Servicio.objects.filter(id=cliente.servicio_id).select_related('empresa').first() if cliente.servicio_id else None
    empresa_nombre = servicio.empresa.nombre if servicio and servicio.empresa_id else '-'
    servicio_nombre = servicio.nombre if servicio else '-'
    producto = (cliente.producto or '').strip() or '-'
    vendedor = _vendedor_nombre_cliente(cliente) or '-'
    estado_venta_legacy = _estado_venta_cliente(cliente)
    respuestas_legacy = list(cliente.respuestas_formulario.filter(cliente_empresa__isnull=True, estado='1').order_by('nombre_campo'))
    return [{
        'empresa_nombre': empresa_nombre,
        'servicio_nombre': servicio_nombre,
        'producto': producto,
        'tipo_cliente': '-',
        'vendedor': vendedor,
        'cerrador': _cerrador_por_producto(cliente, None),
        'estado_venta': estado_venta_legacy,
        'respuestas': respuestas_legacy,
    }]


def _estado_venta_por_producto(cliente, cliente_empresa):
    """Estado de venta del producto (ClienteEmpresa). Si cliente_empresa es None, usa estado a nivel cliente."""
    if cliente_empresa:
        # Historial de ESTE producto (prefetched)
        for h in cliente_empresa.historial_estados_venta.all():
            if h and h.activo:
                return h.estado or 'venta_iniciada'
        # Legacy: historial con cliente_empresa null (prefetched en cliente)
        h_legacy = next((x for x in cliente.historial_estados_venta.all() if x.cliente_empresa_id is None and x.activo), None)
        return h_legacy.estado if h_legacy else 'venta_iniciada'
    return _estado_venta_cliente(cliente)


def _nombre_persona(p):
    """Nombre legible de una Persona (usuario_registra)."""
    if not p:
        return ''
    return getattr(p, 'nombre_completo', None) or (f'{getattr(p, "first_name", "")} {getattr(p, "last_name", "")}'.strip()) or str(p)


def _vendedor_por_producto(cliente, cliente_empresa):
    """
    Vendedor del producto desde la relación directa ClienteEmpresa.vendedor.
    Si no existe en el producto, usa fallback del formulario legacy del cliente.
    """
    if cliente_empresa:
        # 1) Vendedor del producto en ClienteEmpresa (relación directa producto-vendedor)
        if cliente_empresa.vendedor_id:
            v = cliente_empresa.vendedor
            return getattr(v, 'nombre_completo', None) or str(v) if v else ''
        # No usar usuario_registra/historial para evitar mostrar usuario en sesión como vendedor
    return _vendedor_nombre_cliente(cliente) or ''


def _cerrador_por_producto(cliente, cliente_empresa):
    """
    Cerrador del producto: nombre completo desde ClienteEmpresa.cerrador.
    Si no hay FK, intenta resolver el ID guardado en la respuesta del formulario.
    """
    from apps.persona.models import Vendedor

    if cliente_empresa:
        if cliente_empresa.cerrador_id:
            c = cliente_empresa.cerrador
            return getattr(c, 'nombre_completo', None) or str(c) if c else ''
        r = cliente_empresa.respuestas_formulario.filter(nombre_campo__iexact='cerrador').first()
        if r and str(r.respuesta_campo or '').strip():
            raw = str(r.respuesta_campo).strip()
            try:
                v = Vendedor.objects.filter(fecha_elimina__isnull=True).get(id=int(raw))
                return v.nombre_completo
            except (ValueError, Vendedor.DoesNotExist):
                return raw
        return ''
    # Legacy: respuesta a nivel cliente (sin ClienteEmpresa)
    r = cliente.respuestas_formulario.filter(cliente_empresa__isnull=True, nombre_campo__iexact='cerrador').first()
    if r and str(r.respuesta_campo or '').strip():
        raw = str(r.respuesta_campo).strip()
        try:
            v = Vendedor.objects.filter(fecha_elimina__isnull=True).get(id=int(raw))
            return v.nombre_completo
        except (ValueError, Vendedor.DoesNotExist):
            return raw
    return ''


def _format_fecha_excel(dt):
    if not dt:
        return ''
    if timezone.is_naive(dt):
        dt = timezone.make_aware(dt, timezone.get_current_timezone())
    return timezone.localtime(dt).strftime('%d/%m/%Y %H:%M')


def _carga_masiva_excel(cliente):
    return 'SÍ' if cliente.creado_por_carga_masiva else 'NO'


def _productos_para_excel(cliente):
    """
    Lista de dicts por producto del cliente para Excel. Estado y vendedor son POR PRODUCTO:
    del HistorialEstadoVenta de ese producto (cliente_empresa), no del último ni del cliente.
    """
    from apps.servicio.models import Servicio
    empresas = list(cliente.cliente_empresas.all())
    if empresas:
        filas = []
        for ce in empresas:
            cups_luz, cups_gas = _cups_valores_cliente_empresa(ce)
            filas.append({
                'empresa_nombre': (ce.empresa.nombre if ce.empresa else ''),
                'servicio_nombre': (ce.servicio.nombre if ce.servicio else ''),
                'producto': ce.producto or '',
                'estado_venta': _estado_venta_por_producto(cliente, ce),
                'vendedor': _vendedor_por_producto(cliente, ce),
                'numero_cups': _conteo_cups_cliente_empresa(ce),
                'cups_luz': cups_luz,
                'cups_gas': cups_gas,
                'fecha_registra': ce.fecha_registra,
            })
        return filas
    servicio = Servicio.objects.filter(id=cliente.servicio_id).select_related('empresa').first() if cliente.servicio_id else None
    empresa_nombre = servicio.empresa.nombre if servicio and servicio.empresa_id else ''
    servicio_nombre = servicio.nombre if servicio else ''
    producto = (cliente.producto or '').strip()
    estado_venta = _estado_venta_cliente(cliente)
    vendedor = _vendedor_nombre_cliente(cliente) or ''
    cups_luz, cups_gas = _cups_valores_cliente(cliente)
    return [{
        'empresa_nombre': empresa_nombre,
        'servicio_nombre': servicio_nombre,
        'producto': producto,
        'estado_venta': estado_venta,
        'vendedor': vendedor,
        'numero_cups': _conteo_cups_cliente(cliente),
        'cups_luz': cups_luz,
        'cups_gas': cups_gas,
        'fecha_registra': cliente.fecha_registro,
    }]


def _estilo_tabla_base():
    """Estilo común para tablas del PDF (bordes, padding, fuente)."""
    return [
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ('LEFTPADDING', (0, 0), (-1, -1), 8),
        ('RIGHTPADDING', (0, 0), (-1, -1), 8),
        ('TOPPADDING', (0, 0), (-1, -1), 6),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 6),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#cccccc')),
    ]


def _formatear_estado_venta(valor):
    """Convierte valor interno de estado de venta a texto en MAYÚSCULAS (ej. venta_iniciada → VENTA INICIADA)."""
    if not valor or not str(valor).strip():
        return '-'
    v = str(valor).strip().lower().replace('-', ' ')
    # Mapeos conocidos en mayúsculas para consistencia con el resto del PDF
    mapeo = {
        'venta_iniciada': 'VENTA INICIADA',
        'venta iniciada': 'VENTA INICIADA',
        'completada': 'COMPLETADA',
        'pendiente': 'PENDIENTE',
        'cancelada': 'CANCELADA',
        'en_proceso': 'EN PROCESO',
        'en proceso': 'EN PROCESO',
    }
    if v in mapeo:
        return mapeo[v]
    # Genérico: mayúsculas
    return ' '.join(p.upper() for p in v.split('_') if p)


def _formatear_valor_campo(nombre_campo, valor, estado_venta_formateado=None, vendedor_nombre=None):
    """
    Formatea el valor de un campo para mostrarlo en el PDF.
    - Estado de venta: usa estado_venta_formateado si se pasa (ej. "Venta Iniciada").
    - Cambio de titular: 1, si, true → Sí; 0, no → No.
    - Vendedor: si vendedor_nombre está dado, se muestra el nombre en lugar del ID.
    """
    if valor is None:
        return '-'
    raw = str(valor).strip()
    norm_nombre = (nombre_campo or '').lower().replace(' ', '_').replace('-', ' ')
    if not raw and norm_nombre not in ('estado_venta', 'estado de venta', 'vendedor'):
        return '-'
    # Estado de venta: usar el texto ya formateado (ej. Venta Iniciada)
    if 'estado' in norm_nombre and 'venta' in norm_nombre:
        if estado_venta_formateado is not None:
            return estado_venta_formateado
        return _formatear_estado_venta(raw)
    # Vendedor: mostrar nombre resuelto si está disponible
    if norm_nombre == 'vendedor':
        if vendedor_nombre:
            return vendedor_nombre
        return raw if raw else '-'
    # Cambio de titular: 1 = Sí, 0 = No
    if 'cambio' in norm_nombre and 'titular' in norm_nombre:
        if raw.lower() in ('1', 'si', 'sí', 'true', 'yes', 'verdadero'):
            return 'Sí'
        if raw.lower() in ('0', 'no', 'false', 'none', ''):
            return 'No'
        return raw
    if raw in ('1', '0'):
        return 'Sí' if raw == '1' else 'No'
    return raw


def _formatear_etiqueta_campo(nombre_campo):
    """Devuelve etiqueta legible en MAYÚSCULAS para consistencia (ej. tipo_cliente → TIPO DE CLIENTE)."""
    if not nombre_campo:
        return '-'
    s = str(nombre_campo).strip()
    if s.lower() in ('cambio de titular', 'cambio titular'):
        return 'CAMBIO DE TITULAR'
    if '_' in s and ' ' not in s:
        return s.replace('_', ' ').upper()
    return s.upper()


class ClienteViewSet(viewsets.ModelViewSet):
    permission_classes = [IsAuthenticated]
    filter_backends = [DjangoFilterBackend, SearchFilter]
    filterset_class = ClienteFilter
    search_fields = ['nombre', 'numero_identificacion', 'correo_electronico_o_carta', 'telefono']

    def get_queryset(self):
        qs = Cliente.objects.filter(estado='1').order_by('-fecha_registro')
        prefetch = [
            'respuestas_formulario',
            Prefetch(
                'historial_estados_venta',
                queryset=HistorialEstadoVenta.objects.select_related('usuario_registra'),
            ),
            Prefetch(
                'cliente_empresas',
                queryset=ClienteEmpresa.objects.filter(estado='1')
                .select_related(
                    'empresa', 'servicio', 'servicio__empresa',
                    'usuario_registra', 'vendedor', 'cerrador',
                )
                .prefetch_related(
                    Prefetch(
                        'historial_estados_venta',
                        queryset=HistorialEstadoVenta.objects.filter(activo=True).select_related('usuario_registra'),
                    ),
                    Prefetch(
                        'respuestas_formulario',
                        queryset=FormularioCliente.objects.filter(estado='1').order_by('nombre_campo'),
                    ),
                )
                .order_by('id'),
            ),
        ]
        qs = qs.prefetch_related(*prefetch)
        return qs

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return ClienteDetalleSerializer
        if self.action in ('update', 'partial_update'):
            return ClienteUpdateSerializer
        return ClienteSerializer

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            response = self.get_paginated_response(serializer.data)
            page_ids = [obj.pk for obj in page]
            productos_filtrados = ClienteEmpresa.objects.filter(
                estado='1', cliente__in=queryset
            )
            page_productos = productos_filtrados.filter(cliente_id__in=page_ids) if page_ids else productos_filtrados.none()
            q_ong = Q(empresa__nombre__iexact='ONG') | Q(servicio__empresa__nombre__iexact='ONG')
            q_telefonia = (
                Q(empresa__nombre__iexact='Telefonía') | Q(empresa__nombre__iexact='Telefonia')
                | Q(servicio__empresa__nombre__iexact='Telefonía') | Q(servicio__empresa__nombre__iexact='Telefonia')
            )
            cups_registrados = FormularioCliente.objects.filter(
                estado='1',
                cliente__in=queryset,
            ).filter(
                Q(nombre_campo__icontains='cups') | Q(nombre_campo__icontains='cup'),
            ).filter(
                Q(cliente_empresa__isnull=True) | Q(cliente_empresa__estado='1'),
            )
            response.data['productos_pagina_cups'] = cups_registrados.filter(cliente_id__in=page_ids).count()
            response.data['productos_pagina_ong'] = page_productos.filter(q_ong).count()
            response.data['productos_pagina_telefonia'] = page_productos.filter(q_telefonia).count()
            response.data['productos_total_cups'] = cups_registrados.count()
            response.data['productos_total_ong'] = productos_filtrados.filter(q_ong).count()
            response.data['productos_total_telefonia'] = productos_filtrados.filter(q_telefonia).count()
            return response
        serializer = self.get_serializer(queryset, many=True)
        return Response(serializer.data)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        instance.estado = '0'
        instance.usuario_elimina = request.user
        instance.fecha_elimina = timezone.now()
        instance.save()
        return Response(
            {'mensaje': 'Cliente eliminado correctamente.'},
            status=status.HTTP_200_OK,
        )

    def create(self, request, *args, **kwargs):
        serializer = ClienteCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        cliente = serializer.save()
        return Response(
            {
                'mensaje': 'Cliente creado exitosamente.',
                'data': ClienteSerializer(cliente).data,
            },
            status=status.HTTP_201_CREATED,
        )

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = ClienteUpdateSerializer(instance, data=request.data, partial=partial, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response({
            'mensaje': 'Cliente actualizado correctamente.',
            'data': ClienteDetalleSerializer(instance).data,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path=r'productos/(?P<producto_id>[^/.]+)/detalle')
    def detalle_producto(self, request, pk=None, producto_id=None):
        """
        Devuelve solo la información que usa el modal del producto (ojito).
        No incluye cliente (el front ya lo tiene en estado); producto sin id.
        """
        cliente = self.get_object()
        try:
            ce = cliente.cliente_empresas.get(pk=producto_id)
        except ClienteEmpresa.DoesNotExist:
            return Response({'detalle': 'Producto no encontrado.'}, status=status.HTTP_404_NOT_FOUND)
        return Response({
            'producto': ClienteEmpresaDetalleModalSerializer(ce).data,
        })

    @action(detail=True, methods=['post'], url_path='agregar-producto')
    def agregar_producto(self, request, pk=None):
        """Agrega un nuevo producto a un cliente existente (sin duplicar datos del cliente)."""
        cliente = self.get_object()
        serializer = ClienteAgregarProductoSerializer(
            data=request.data,
            context={'request': request, 'cliente': cliente}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {'mensaje': 'Producto agregado correctamente.'},
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=['post'], url_path='actualizar-producto')
    def actualizar_producto(self, request, pk=None):
        """Actualiza un producto (ClienteEmpresa) existente, incluido el vendedor del producto."""
        cliente = self.get_object()
        serializer = ClienteActualizarProductoSerializer(
            data=request.data,
            context={'request': request, 'cliente': cliente},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(
            {'mensaje': 'Producto actualizado correctamente.'},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='cambiar-estado')
    def cambiar_estado(self, request, pk=None):
        """
        Cambia el estado de venta (y opcionalmente el vendedor) de un producto o del cliente.
        - cliente_empresa_id: si se envía, actualiza el historial de ESE producto; si no, a nivel cliente (legacy).
        - vendedor_id: opcional; id de Persona que quedará como usuario_registra en el historial.
        """
        cliente = self.get_object()
        nuevo_estado = (request.data.get('estado') or '').strip() or 'pendiente'
        cliente_empresa_id = request.data.get('cliente_empresa_id')
        vendedor_id = request.data.get('vendedor_id')
        cliente_empresa = None
        if cliente_empresa_id is not None:
            try:
                cliente_empresa = ClienteEmpresa.objects.get(
                    pk=cliente_empresa_id,
                    cliente=cliente,
                    estado='1',
                )
            except (ClienteEmpresa.DoesNotExist, ValueError, TypeError):
                return Response(
                    {'error': 'cliente_empresa_id no válido o no pertenece a este cliente.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        usuario_registra = None
        if vendedor_id is not None:
            from apps.persona.models import Persona
            try:
                usuario_registra = Persona.objects.get(pk=vendedor_id)
            except (Persona.DoesNotExist, ValueError, TypeError):
                pass
        _cambiar_estado_venta(
            cliente, nuevo_estado, request.user,
            cliente_empresa=cliente_empresa,
            usuario_registra=usuario_registra,
        )
        return Response({
            'mensaje': 'Estado actualizado correctamente.',
            'estado': nuevo_estado,
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='descargar-pdf')
    def descargar_pdf(self, request, pk=None):
        """
        Genera un PDF con una página por cada producto del cliente.
        Cada página incluye: datos del cliente, información del producto (empresa/servicio/producto)
        y respuestas del formulario, con espacio reservado para contrato y firmas.
        """
        cliente = self.get_object()
        productos = _productos_para_pdf(cliente)
        fecha_generacion = timezone.now().strftime('%d/%m/%Y %H:%M')

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=A4,
            rightMargin=1.8 * cm,
            leftMargin=1.8 * cm,
            topMargin=1.8 * cm,
            bottomMargin=2.2 * cm,
        )
        styles = getSampleStyleSheet()
        color_titulo = colors.HexColor('#1e3a5f')
        color_seccion = colors.HexColor('#2c5282')
        color_etiqueta = colors.HexColor('#4a5568')
        color_valor = colors.HexColor('#2d3748')
        color_bg_etiqueta = colors.HexColor('#edf2f7')
        color_pie = colors.HexColor('#718096')

        def _pie_pagina(canvas, document):
            canvas.saveState()
            canvas.setFont('Helvetica', 8)
            canvas.setFillColor(color_pie)
            w = document.pagesize[0]
            canvas.drawCentredString(w / 2, 1.2 * cm, f'Documento generado el {fecha_generacion}')
            canvas.restoreState()

        header_style = ParagraphStyle(
            'pdf_header',
            parent=styles['Normal'],
            fontSize=8,
            textColor=color_pie,
            spaceAfter=2,
            alignment=2,
        )
        title_style = ParagraphStyle(
            'pdf_title',
            parent=styles['Heading1'],
            fontSize=13,
            spaceBefore=0,
            spaceAfter=10,
            textColor=color_titulo,
            fontName='Helvetica-Bold',
        )
        section_style = ParagraphStyle(
            'pdf_section',
            parent=styles['Heading2'],
            fontSize=10,
            spaceBefore=16,
            spaceAfter=6,
            textColor=color_seccion,
            fontName='Helvetica-Bold',
        )
        note_style = ParagraphStyle(
            'pdf_note',
            parent=styles['Normal'],
            fontSize=9,
            textColor=color_pie,
        )
        elements = []
        norm_campo = lambda s: (s or '').lower().strip().replace(' ', '_')

        def _es_campo_tipo_cliente_pdf(nombre):
            """Excluye tipo de cliente del bloque 3 (no duplicar con sección 2 ni con el modelo)."""
            n = norm_campo(nombre)
            if n in ('tipo_cliente', 'tipo_de_cliente'):
                return True
            return n.replace('_', ' ') == 'tipo de cliente'

        for idx, prod in enumerate(productos):
            respuestas_producto = prod.get('respuestas') or []
            respuestas_solo_formulario = [
                r
                for r in respuestas_producto
                if norm_campo(r.nombre_campo) not in ('vendedor', 'comercial', 'cerrador')
                and not _es_campo_tipo_cliente_pdf(r.nombre_campo)
            ]
            estado_venta_producto_raw = prod.get('estado_venta')
            estado_venta_producto = _formatear_estado_venta(estado_venta_producto_raw) if estado_venta_producto_raw else '-'
            if idx > 0:
                elements.append(PageBreak())

            elements.append(Paragraph('DOCUMENTO CONFIDENCIAL', header_style))
            elements.append(Spacer(1, 4))

            titulo_producto = prod['producto'] if prod['producto'] != '-' else f'Producto {idx + 1}'
            elements.append(Paragraph(f'ESPACIO DE CONTRATO — {titulo_producto}', title_style))
            elements.append(Spacer(1, 14))

            # 1. DATOS DEL CLIENTE (estado de venta es el de ESTE producto)
            elements.append(Paragraph('1. DATOS DEL CLIENTE', section_style))
            datos_cliente = [
                ['NOMBRE', cliente.nombre or '-'],
                ['TIPO DE IDENTIFICACIÓN', cliente.tipo_identificacion or '-'],
                ['NÚMERO DE IDENTIFICACIÓN', cliente.numero_identificacion or '-'],
                ['TELÉFONO', cliente.telefono or '-'],
                ['CORREO O CARTA', cliente.correo_electronico_o_carta or '-'],
                ['ESTADO DE VENTA', estado_venta_producto],
            ]
            t_cli = Table(datos_cliente, colWidths=[5 * cm, 10.5 * cm])
            t_cli.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (0, -1), color_bg_etiqueta),
                ('TEXTCOLOR', (0, 0), (0, -1), color_etiqueta),
                ('FONTNAME', (0, 0), (0, -1), 'Helvetica'),
                ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
                ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                ('TEXTCOLOR', (1, 0), (1, -1), color_valor),
                * _estilo_tabla_base(),
            ]))
            elements.append(t_cli)

            # 2. EMPRESA Y PRODUCTO (relación cliente_empresas)
            elements.append(Paragraph('2. EMPRESA Y PRODUCTO ASOCIADO', section_style))
            datos_empresa = [
                ['SERVICIO', prod['empresa_nombre']],
                ['CONTRATISTA', prod['servicio_nombre']],
                ['PRODUCTO', prod['producto']],
                ['TIPO DE CLIENTE', prod['tipo_cliente']],
            ]
            t_emp = Table(datos_empresa, colWidths=[5 * cm, 10.5 * cm])
            t_emp.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (0, -1), color_bg_etiqueta),
                ('TEXTCOLOR', (0, 0), (0, -1), color_etiqueta),
                ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
                ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                ('TEXTCOLOR', (1, 0), (1, -1), color_valor),
                * _estilo_tabla_base(),
            ]))
            elements.append(t_emp)

            # 3. INFORMACIÓN DEL FORMULARIO (todos los campos excepto vendedor/comercial/cerrador)
            elements.append(Paragraph('3. INFORMACIÓN DEL FORMULARIO', section_style))
            datos_form = [
                [
                    _formatear_etiqueta_campo(r.nombre_campo),
                    _formatear_valor_campo(
                        r.nombre_campo,
                        r.respuesta_campo,
                        estado_venta_formateado=estado_venta_producto,
                        vendedor_nombre=None,
                    ),
                ]
                for r in respuestas_solo_formulario
            ]
            if datos_form:
                t_form = Table(datos_form, colWidths=[5 * cm, 10.5 * cm])
                t_form.setStyle(TableStyle([
                    ('BACKGROUND', (0, 0), (0, -1), color_bg_etiqueta),
                    ('TEXTCOLOR', (0, 0), (0, -1), color_etiqueta),
                    ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
                    ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                    ('TEXTCOLOR', (1, 0), (1, -1), color_valor),
                    * _estilo_tabla_base(),
                ]))
                elements.append(t_form)
            else:
                elements.append(Paragraph('Sin respuestas de formulario registradas.', note_style))

            # 4. DATOS DEL VENDEDOR (comercial y cerrador por producto; nombres, no IDs)
            vendedor_producto = prod.get('vendedor') or '-'
            cerrador_producto = (prod.get('cerrador') or '').strip()
            elements.append(Paragraph('4. DATOS DEL VENDEDOR', section_style))
            datos_vendedor = [
                ['VENDEDOR ASIGNADO', vendedor_producto],
            ]
            if cerrador_producto:
                datos_vendedor.append(['CERRADOR', cerrador_producto])
            t_vend = Table(datos_vendedor, colWidths=[5 * cm, 10.5 * cm])
            t_vend.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (0, -1), color_bg_etiqueta),
                ('TEXTCOLOR', (0, 0), (0, -1), color_etiqueta),
                ('ALIGN', (0, 0), (0, -1), 'RIGHT'),
                ('ALIGN', (1, 0), (1, -1), 'LEFT'),
                ('TEXTCOLOR', (1, 0), (1, -1), color_valor),
                * _estilo_tabla_base(),
            ]))
            elements.append(t_vend)

        doc.build(elements, onFirstPage=_pie_pagina, onLaterPages=_pie_pagina)
        buffer.seek(0)
        response = HttpResponse(buffer.getvalue(), content_type='application/pdf')
        nombre_safe = (cliente.nombre or 'contrato').replace(' ', '_')[:50]
        response['Content-Disposition'] = f'attachment; filename="cliente_{cliente.id}_{nombre_safe}.pdf"'
        return response

    @action(detail=False, methods=['get'], url_path='exportar-excel')
    def exportar_excel(self, request):
        """
        Exporta clientes a Excel: una fila por producto.
        Datos del cliente (nombre, identificación, fechas de cliente, carga masiva) con merge vertical.
        Por producto: CUPS, servicio, compañía, fecha de producto, estado y vendedor.
        """
        queryset = self.filter_queryset(self.get_queryset())
        wb = Workbook()
        ws = wb.active
        ws.title = 'Clientes'

        def _mayus(s):
            return (s or '').strip().upper() if isinstance(s, str) else str(s or '').upper()

        # Columnas 1-7: datos del cliente (merge si varios productos)
        headers = [
            'NOMBRE', 'TIPO IDENTIFICACIÓN', 'NÚMERO IDENTIFICACIÓN', 'TELÉFONO', 'CORREO ELECTRÓNICO O CARTA',
            'FECHA CREACIÓN CLIENTE', 'CARGA MASIVA',
            'NÚMERO DE CUPS', 'CUPS LUZ', 'CUPS GAS',
            'SERVICIO', 'COMPAÑÍA ACTUAL', 'TIPO PRODUCTO', 'FECHA CREACIÓN PRODUCTO',
            'ESTADO VENTA', 'VENDEDOR',
        ]
        ws.append(headers)

        CLIENT_MERGE_COLS = 7
        merge_ranges = []
        data_row = 2
        fecha_cliente = ''
        carga_masiva = ''

        for c in queryset:
            productos = _productos_para_excel(c)
            start_row = data_row
            fecha_cliente = _format_fecha_excel(c.fecha_registro)
            carga_masiva = _carga_masiva_excel(c)
            for idx, prod in enumerate(productos):
                estado_venta = _formatear_estado_venta(prod['estado_venta']) if prod.get('estado_venta') else ''
                vendedor = prod.get('vendedor') or ''
                fila_producto = [
                    prod.get('numero_cups', 0),
                    (prod.get('cups_luz') or '').strip(),
                    (prod.get('cups_gas') or '').strip(),
                    _mayus(prod['empresa_nombre']),
                    _mayus(prod['servicio_nombre']),
                    _mayus(prod['producto']),
                    _format_fecha_excel(prod.get('fecha_registra')),
                    _mayus(estado_venta),
                    _mayus(vendedor),
                ]
                if idx == 0:
                    ws.append([
                        _mayus(c.nombre),
                        _mayus(c.tipo_identificacion),
                        _mayus(c.numero_identificacion),
                        _mayus(c.telefono),
                        _mayus(c.correo_electronico_o_carta),
                        fecha_cliente,
                        carga_masiva,
                        *fila_producto,
                    ])
                else:
                    ws.append([''] * CLIENT_MERGE_COLS + fila_producto)
                data_row += 1
            if len(productos) > 1:
                merge_ranges.append((start_row, data_row - 1))

        for start_row, end_row in merge_ranges:
            for col in range(1, CLIENT_MERGE_COLS + 1):
                ws.merge_cells(start_row=start_row, start_column=col, end_row=end_row, end_column=col)

        # Estilo profesional: encabezado en negrita y fondo
        header_fill = PatternFill(start_color='1e3a5f', end_color='1e3a5f', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF', size=11)
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin'),
        )
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = thin_border

        column_widths = [22, 18, 20, 14, 28, 20, 14, 14, 24, 24, 22, 22, 22, 20, 16, 22]
        for col, width in enumerate(column_widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = width

        for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
            for cell in row:
                cell.border = thin_border
                cell.alignment = Alignment(vertical='center', wrap_text=True)

        ws.freeze_panes = 'A2'

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="clientes.xlsx"'
        return response

    @action(detail=False, methods=['get'], url_path='descargar-plantilla')
    def descargar_plantilla(self, request):
        """
        Descarga plantilla Excel para importación masiva de clientes.
        Columnas: Nombre completo, Tipo identificación (NIE/PAS/DNI/CIF), Nº identificación,
        Cuenta bancaria, Dirección, Teléfono, Correo o carta o papel, Compañía anterior,
        Compañía actual (selector), Producto, CUPS LUZ, CUPS GAS, Tipo cliente,
        Mantenimiento (opcional si/no), Fibra (opcional).
        """
        from apps.core.choices import TIPO_IDENTIFICACION
        from apps.formularios.models import Campo as CampoForm
        from apps.servicio.models import Servicio as ServicioModel
        from django.db.models import Q
        from openpyxl.worksheet.datavalidation import DataValidation

        wb = Workbook()
        ws = wb.active
        ws.title = 'Clientes'

        headers = [
            'Nombre completo',
            'Tipo identificación',
            'Número identificación',
            'Cuenta bancaria',
            'Dirección',
            'Teléfono',
            'Correo o carta o papel',
            'Compañía anterior',
            'Compañía actual',
            'Producto',
            'CUPS LUZ',
            'CUPS GAS',
            'Tipo cliente',
            'Mantenimiento',
            'Fibra',
        ]
        ws.append(headers)

        # Estilo encabezado
        header_fill = PatternFill(start_color='1e3a5f', end_color='1e3a5f', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF', size=11)
        thin_border = Border(
            left=Side(style='thin'),
            right=Side(style='thin'),
            top=Side(style='thin'),
            bottom=Side(style='thin'),
        )
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = thin_border

        # Obtener productos para ejemplo (antes de crear hoja Opciones)
        nombres_producto = ['producto', 'Productos', 'Tipo producto', 'tipo de producto']
        q_producto = Q()
        for n in nombres_producto:
            q_producto |= Q(nombre__iexact=n)
        campos_producto_ej = CampoForm.objects.filter(
            fecha_elimina__isnull=True, tipo='select'
        ).filter(q_producto).prefetch_related('opciones')
        primer_producto = ''
        for cp in campos_producto_ej:
            op = cp.opciones.filter(activo=True, estado='1').order_by('orden', 'id').first()
            if op:
                primer_producto = (op.value or op.label or '').strip()
                break

        # Obtener opciones Tipo de cliente (campo select en Configuración)
        nombres_tipo_cliente = [
            'tipo_cliente', 'tipo de cliente', 'Tipo de cliente', 'Tipo Cliente', 'tipo cliente', 'Tipo cliente',
        ]
        q_tipo_cliente = Q()
        for n in nombres_tipo_cliente:
            q_tipo_cliente |= Q(nombre__iexact=n)
        campos_tipo_cliente = CampoForm.objects.filter(
            fecha_elimina__isnull=True, tipo='select'
        ).filter(q_tipo_cliente).prefetch_related('opciones')
        tipo_cliente_opciones = []
        for ctc in campos_tipo_cliente:
            for op in ctc.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
                v = (op.value or op.label or '').strip()
                if v and v not in tipo_cliente_opciones:
                    tipo_cliente_opciones.append(v)

        # Obtener opciones Fibra (campo select en Configuración)
        nombres_fibra = ['fibra', 'Fibra']
        q_fibra = Q()
        for n in nombres_fibra:
            q_fibra |= Q(nombre__iexact=n)
        campos_fibra = CampoForm.objects.filter(
            fecha_elimina__isnull=True, tipo='select'
        ).filter(q_fibra).prefetch_related('opciones')
        fibra_opciones_lista = []
        nombre_campo_fibra = ''
        for cf in campos_fibra:
            nombre_campo_fibra = cf.nombre
            for op in cf.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
                v = (op.value or op.label or '').strip()
                if v and v not in fibra_opciones_lista:
                    fibra_opciones_lista.append(v)

        # Fila de ejemplo (campos opcionales vacíos por defecto)
        ws.append([
            'Juan Pérez',
            'DNI',
            '12345678A',
            'ES12 3456 7890 1234 5678 90',
            'Calle Ejemplo 123',
            '600123456',
            'ejemplo@correo.com',
            'Empresa anterior S.L.',
            'Nombre compañía actual',
            primer_producto or '',
            '',
            '',
            '',
            '',
            '',
        ])

        # Hoja Opciones con valores válidos para validación
        ws_opciones = wb.create_sheet('Opciones', 1)
        ws_opciones['A1'] = 'Tipo identificación'
        for i, (val, _) in enumerate(TIPO_IDENTIFICACION, start=2):
            ws_opciones.cell(row=i, column=1, value=val)
        ws_opciones['B1'] = 'Compañías actuales'
        servicios = ServicioModel.objects.filter(estado='1', fecha_elimina__isnull=True).order_by('nombre')
        for i, s in enumerate(servicios, start=2):
            ws_opciones.cell(row=i, column=2, value=s.nombre or '')
        ws_opciones['C1'] = 'Mantenimiento'
        ws_opciones['C2'] = 'si'
        ws_opciones['C3'] = 'no'
        ws_opciones['D1'] = 'Productos'
        campos_producto = CampoForm.objects.filter(
            fecha_elimina__isnull=True, tipo='select'
        ).filter(q_producto).prefetch_related('opciones')
        productos_vistos = {}
        row_prod = 2
        for cp in campos_producto:
            for op in cp.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
                v = (op.value or op.label or '').strip()
                if v and v not in productos_vistos:
                    productos_vistos[v] = True
                    ws_opciones.cell(row=row_prod, column=4, value=v)
                    row_prod += 1

        # Fibra (col E en Opciones) - opciones del campo select Fibra
        ws_opciones['E1'] = 'Fibra'
        row_fibra = 2
        for v in fibra_opciones_lista:
            ws_opciones.cell(row=row_fibra, column=5, value=v)
            row_fibra += 1
        ws_opciones['F1'] = 'Tipo cliente'
        row_tc = 2
        for v in tipo_cliente_opciones:
            ws_opciones.cell(row=row_tc, column=6, value=v)
            row_tc += 1

        # Validación de datos: Tipo identificación (col B)
        tipo_opts = ','.join(v[0] for v in TIPO_IDENTIFICACION)
        dv_tipo = DataValidation(
            type='list',
            formula1=f'"{tipo_opts}"',
            allow_blank=True,
        )
        dv_tipo.add(f'B2:B1000')
        ws.add_data_validation(dv_tipo)

        # Validación: Compañía actual (col I) - referencia a hoja Opciones
        if servicios.exists():
            n_serv = servicios.count() + 1
            dv_comp = DataValidation(
                type='list',
                formula1=f"Opciones!$B$2:$B${n_serv}",
                allow_blank=True,
            )
            dv_comp.add('I2:I1000')
            ws.add_data_validation(dv_comp)

        # Validación: Producto (col J) - referencia a hoja Opciones
        if productos_vistos:
            n_prod = row_prod
            dv_prod = DataValidation(
                type='list',
                formula1=f"Opciones!$D$2:$D${n_prod}",
                allow_blank=True,
            )
            dv_prod.add('J2:J1000')
            ws.add_data_validation(dv_prod)

        # Validación: Tipo cliente (col M) - opciones del backend
        if tipo_cliente_opciones:
            n_tc = row_tc
            dv_tc = DataValidation(
                type='list',
                formula1=f"Opciones!$F$2:$F${n_tc}",
                allow_blank=True,
            )
            dv_tc.add('M2:M1000')
            ws.add_data_validation(dv_tc)

        # Validación: Mantenimiento (col N) - opcional, no obligatorio
        dv_mant = DataValidation(type='list', formula1='"si,no"', allow_blank=True)
        dv_mant.add('N2:N1000')
        ws.add_data_validation(dv_mant)

        # Validación: Fibra (col O) - opcional, opciones del campo en Configuración
        if fibra_opciones_lista:
            n_fibra = row_fibra
            dv_fibra = DataValidation(
                type='list',
                formula1=f"Opciones!$E$2:$E${n_fibra}",
                allow_blank=True,
            )
            dv_fibra.add('O2:O1000')
            ws.add_data_validation(dv_fibra)

        column_widths = [22, 18, 18, 28, 28, 14, 24, 22, 28, 18, 20, 20, 18, 14, 14]
        for col, width in enumerate(column_widths, start=1):
            ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = width

        for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
            for cell in row:
                cell.border = thin_border

        buffer = io.BytesIO()
        wb.save(buffer)
        buffer.seek(0)
        response = HttpResponse(
            buffer.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        response['Content-Disposition'] = 'attachment; filename="plantilla_importar_clientes.xlsx"'
        return response

    @action(detail=False, methods=['post'], url_path='importar-excel')
    def importar_excel(self, request):
        """
        Importa clientes desde Excel.
        Validación completa del archivo (fase 1); persistencia atómica solo si no hay errores (fase 2).

        Columnas: Nombre completo, Tipo identificación (NIE/PAS/DNI/CIF), Nº identificación,
        Cuenta bancaria, Dirección, Teléfono, Correo o carta o papel, Compañía anterior,
        Compañía actual (selector), Producto, CUPS LUZ, CUPS GAS, Tipo cliente,
        Mantenimiento (opcional si/no), Fibra (opcional; vacío permitido).
        """
        archivo = request.FILES.get('archivo') or request.FILES.get('file')

        if not archivo:
            return Response(
                {
                    'success': False,
                    'errors': [{'fila': None, 'columna': 'Archivo', 'mensaje': 'Debe adjuntar un archivo Excel.', 'texto': 'Debe adjuntar un archivo Excel.'}],
                    'errores': ['Debe adjuntar un archivo Excel.'],
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        result = run_excel_import(request, archivo)
        return Response(result['body'], status=result['http_status'])

    @action(detail=True, methods=['post'], url_path='subir-documentos')
    def subir_documentos(self, request, pk=None):
        """Sube documento_dni y/o documento_factura. Permite primera carga para cualquier cliente."""
        cliente = self.get_object()
        doc_dni = request.FILES.get('documento_dni')
        doc_factura = request.FILES.get('documento_factura')
        if not doc_dni and not doc_factura:
            return Response(
                {'error': 'Debe adjuntar al menos documento_dni o documento_factura.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if doc_dni:
            cliente.documento_dni = doc_dni
        if doc_factura:
            cliente.documento_factura = doc_factura
        update_f = []
        if doc_dni:
            update_f.append('documento_dni')
        if doc_factura:
            update_f.append('documento_factura')
        cliente.save(update_fields=update_f)
        return Response({'mensaje': 'Documentos subidos correctamente.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='documento-dni')
    def documento_dni(self, request, pk=None):
        """Devuelve el PDF del DNI del cliente."""
        cliente = self.get_object()
        if not cliente.documento_dni:
            return Response({'error': 'No hay documento DNI.'}, status=status.HTTP_404_NOT_FOUND)
        from django.http import FileResponse
        return FileResponse(cliente.documento_dni.open('rb'), as_attachment=False, content_type='application/pdf')

    @action(detail=True, methods=['get'], url_path='documento-factura')
    def documento_factura(self, request, pk=None):
        """Devuelve el PDF de la factura del cliente."""
        cliente = self.get_object()
        if not cliente.documento_factura:
            return Response({'error': 'No hay documento de factura.'}, status=status.HTTP_404_NOT_FOUND)
        from django.http import FileResponse
        return FileResponse(cliente.documento_factura.open('rb'), as_attachment=False, content_type='application/pdf')

    @action(detail=True, methods=['get'], url_path='descargar-documento-dni')
    def descargar_documento_dni(self, request, pk=None):
        """Descarga el PDF del DNI del cliente."""
        cliente = self.get_object()
        if not cliente.documento_dni:
            return Response({'error': 'No hay documento DNI.'}, status=status.HTTP_404_NOT_FOUND)
        from django.http import FileResponse
        response = FileResponse(cliente.documento_dni.open('rb'), as_attachment=True, filename='dni_cliente.pdf')
        response['Content-Type'] = 'application/pdf'
        return response

    @action(detail=True, methods=['get'], url_path='descargar-documento-factura')
    def descargar_documento_factura(self, request, pk=None):
        """Descarga el PDF de la factura del cliente."""
        cliente = self.get_object()
        if not cliente.documento_factura:
            return Response({'error': 'No hay documento de factura.'}, status=status.HTTP_404_NOT_FOUND)
        from django.http import FileResponse
        response = FileResponse(cliente.documento_factura.open('rb'), as_attachment=True, filename='factura_cliente.pdf')
        response['Content-Type'] = 'application/pdf'
        return response
