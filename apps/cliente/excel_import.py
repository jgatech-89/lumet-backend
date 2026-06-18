"""
Importación masiva de clientes desde Excel: validación previa (todo el archivo) y persistencia atómica.
Soporta CUPS (energía) y Telefonía.
"""
import io
import re
import unicodedata
from collections import defaultdict

from django.db import transaction, IntegrityError
from django.db.models import Prefetch, Q
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation
from rest_framework.exceptions import ValidationError as DRFValidationError

from apps.core.choices import TIPO_IDENTIFICACION
from apps.formularios.models import Campo as CampoForm
from apps.formularios.services import get_campos_formulario
from apps.servicio.models import Servicio as ServicioModel

from .models import Cliente, ClienteEmpresa, FormularioCliente, HistorialEstadoVenta
from .serializers import ClienteCreateSerializer, _cups_valores_cliente_empresa


class ExcelImportPersistError(Exception):
    """Errores de validación en la fase de persistencia (transacción revertida)."""

    def __init__(self, errores_items):
        self.errores_items = errores_items
        super().__init__()


# Nombres de columna idénticos a la fila de encabezados del Excel de importación
EXCEL_COLUMN_BY_SERIALIZER_FIELD = {
    'nombre': 'Nombre completo',
    'tipo_identificacion': 'Tipo identificación',
    'numero_identificacion': 'Número identificación',
    'cuenta_bancaria': 'Cuenta bancaria',
    'direccion': 'Dirección',
    'telefono': 'Teléfono',
    'correo_electronico_o_carta': 'Correo o carta o papel',
    'compania_anterior': 'Compañía anterior',
    'compania_actual': 'Compañía actual',
    'servicio_id': 'Compañía actual',
    'producto': 'Producto',
    'respuestas': 'Tipo cliente',
}

TIPO_IMPORT_CUPS = 'cups'
TIPO_IMPORT_TELEFONIA = 'telefonia'
TIPO_IMPORT_ONG = 'ong'
TELEFONIA_MAX_LINEAS_ADICIONALES = 10

ONG_HEADERS = [
    'Nombre completo',
    'Tipo identificación',
    'Número identificación',
    'Cuenta bancaria',
    'Dirección',
    'Teléfono',
    'Correo o carta o papel',
    'Compañía actual',
    'Tipo cliente',
]

TELEFONIA_HEADERS = [
    'Nombre completo',
    'Tipo identificación',
    'Número identificación',
    'Cuenta bancaria',
    'Dirección',
    'Teléfono',
    'Correo o carta o papel',
    'Compañía actual',
    'Tipo cliente',
    'Línea principal',
    'Fibra',
    'TV',
    *[f'Línea adicional {i}' for i in range(1, TELEFONIA_MAX_LINEAS_ADICIONALES + 1)],
]

TELEFONIA_EXCEL_COLUMN_BY_FIELD = {
    'linea_principal': 'Línea principal',
    'fibra': 'Fibra',
    'tv': 'TV',
}


def _infer_columna_excel_desde_mensaje(msg):
    """Para non_field_errors u otras claves sin mapeo directo: deduce la columna por el texto del error."""
    m = (msg or '').lower()
    if 'número de identificación' in m or 'numero de identificacion' in m:
        return 'Número identificación'
    if 'cuenta bancaria' in m:
        return 'Cuenta bancaria'
    if 'nif' in m or ('identificaci' in m and 'fiscal' in m):
        return 'NIF'
    if 'correo' in m or 'carta' in m or 'papel' in m:
        return 'Correo o carta o papel'
    if 'servicio' in m and 'id' in m:
        return 'Compañía actual'
    if 'respuestas' in m and ('campo' in m or 'configurado' in m):
        return 'Tipo cliente'
    if 'cups' in m:
        if 'luz' in m:
            return 'CUPS LUZ'
        if 'gas' in m:
            return 'CUPS GAS'
        return 'CUPS LUZ'
    if 'línea principal' in m or 'linea principal' in m:
        return 'Línea principal'
    if 'fibra' in m:
        return 'Fibra'
    if m.strip() == 'tv' or ' campo "tv"' in m:
        return 'TV'
    if 'línea adicional' in m or 'linea adicional' in m:
        return 'Línea adicional'
    return 'Datos generales'


def _flatten_serializer_error_values(val):
    """Convierte valores anidados de serializer.errors en lista de mensajes str."""
    if val is None:
        return []
    if isinstance(val, dict):
        msgs = []
        for v in val.values():
            msgs.extend(_flatten_serializer_error_values(v))
        return msgs
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val]
    return [str(val)]


def _append_errores_serializer_excel(serializer_errors, row_idx, errores):
    """Un error por campo, con columna = encabezado del Excel (no 'Datos generales' salvo último recurso)."""
    for key, val in serializer_errors.items():
        messages = _flatten_serializer_error_values(val)
        if not messages:
            messages = ['Error de validación']
        for msg in messages:
            if key == 'non_field_errors':
                col = _infer_columna_excel_desde_mensaje(msg)
            else:
                col = EXCEL_COLUMN_BY_SERIALIZER_FIELD.get(key)
                if not col:
                    col = _infer_columna_excel_desde_mensaje(msg)
            errores.append(_err(row_idx, col, msg))


def _norm_key(valor):
    txt = unicodedata.normalize('NFKD', str(valor or '')).encode('ascii', 'ignore').decode('ascii')
    return ' '.join(txt.strip().lower().split())


def _to_str(valor):
    if valor is None:
        return ''
    return str(valor).strip()


def _norm_cups(valor):
    return _to_str(valor).strip().upper()


def _map_select(valor_excel, opciones_validas):
    if not _to_str(valor_excel):
        return ''
    mapa = {_norm_key(v): v for v in opciones_validas if _to_str(v)}
    return mapa.get(_norm_key(valor_excel))


def _err(row_idx, col_name, msg):
    return {
        'fila': row_idx,
        'columna': col_name,
        'mensaje': msg,
        'texto': f'Error en la fila {row_idx}, columna "{col_name}": {msg}',
    }


def _count_cups_en_fila(cups_luz, cups_gas):
    total = 0
    if _to_str(cups_luz):
        total += 1
    if _to_str(cups_gas):
        total += 1
    return total


def _build_import_context():
    """Carga opciones y catálogos una sola vez por importación."""
    tipos_identificacion = [v[0] for v in TIPO_IDENTIFICACION]
    servicios_activos = list(
        ServicioModel.objects.filter(estado='1', fecha_elimina__isnull=True).order_by('nombre')
    )
    servicios_por_nombre_norm = {_norm_key(s.nombre): s for s in servicios_activos if _to_str(s.nombre)}

    nombres_producto = _nombres_campo_producto()
    q_producto = _q_campo_producto()
    campos_producto = CampoForm.objects.filter(
        fecha_elimina__isnull=True, tipo='select'
    ).filter(q_producto).prefetch_related('opciones')
    producto_opciones = []
    for cp in campos_producto:
        for op in cp.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
            v = _to_str(op.value or op.label)
            if v and v not in producto_opciones:
                producto_opciones.append(v)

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
            v = _to_str(op.value or op.label)
            if v and v not in tipo_cliente_opciones:
                tipo_cliente_opciones.append(v)

    return {
        'tipos_identificacion': tipos_identificacion,
        'servicios_por_nombre_norm': servicios_por_nombre_norm,
        'producto_opciones': producto_opciones,
        'tipo_cliente_opciones': tipo_cliente_opciones,
        'campos_tipo_cliente': campos_tipo_cliente,
    }


def _opciones_de_campo(campo):
    if not campo:
        return []
    opciones = []
    for op in campo.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
        v = _to_str(op.value or op.label)
        if v and v not in opciones:
            opciones.append(v)
    return opciones


def _campo_coincide_patron(nombre_campo, patrones):
    nk = _norm_key(nombre_campo)
    for p in patrones:
        if nk == _norm_key(p):
            return True
    return False


def _buscar_campo_en_lista(campos, patrones, *, es_repetir_segun=False):
    for c in campos:
        vs = getattr(c, 'visible_si', None)
        tiene_repetir = isinstance(vs, dict) and bool((vs.get('repetir_segun') or '').strip())
        if es_repetir_segun and not tiene_repetir:
            continue
        if not es_repetir_segun and tiene_repetir:
            continue
        if _campo_coincide_patron(c.nombre, patrones):
            return c
    return None


def _nombre_linea_adicional_indice(nombre_base, indice):
    base = (nombre_base or 'Linea adicional').strip()
    if re.search(r'\([x$]\)', base, re.I):
        return re.sub(r'\([x$]\)', f'({indice})', base, flags=re.I)
    return f'{base} ({indice})'


def _nombres_campo_producto():
    return ['producto', 'Productos', 'Tipo producto', 'tipo de producto', 'Tipo Producto']


def _q_campo_producto():
    q = Q()
    for n in _nombres_campo_producto():
        q |= Q(nombre__iexact=n)
    return q


def _opciones_lista_desde_campos_queryset(qs):
    producto_opciones = []
    for cp in qs.prefetch_related('opciones'):
        for op in cp.opciones.filter(activo=True, estado='1').order_by('orden', 'id'):
            v = _to_str(op.value or op.label)
            if v and v not in producto_opciones:
                producto_opciones.append(v)
    return producto_opciones


def _resolver_opciones_producto_import(empresa_id=None, servicio_id=None):
    """
    Opciones del campo Producto con la misma prioridad que
    GET /api/campos/opciones-por-nombre/?nombre=producto
    """
    qs = CampoForm.objects.filter(
        fecha_elimina__isnull=True, tipo='select',
    ).filter(_q_campo_producto())

    if empresa_id is not None and servicio_id is not None:
        campo = qs.filter(
            Q(empresa_id=empresa_id, servicio_id=servicio_id)
            | Q(empresa_id=empresa_id, servicio_id__isnull=True)
            | Q(empresa_id__isnull=True, servicio_id__isnull=True)
        ).order_by('-empresa_id', '-servicio_id').first()
        if campo:
            return _opciones_de_campo(campo)

    if empresa_id is not None:
        campo = qs.filter(
            Q(empresa_id=empresa_id) | Q(empresa_id__isnull=True)
        ).order_by('-empresa_id').first()
        if campo:
            return _opciones_de_campo(campo)

    # Sin campo específico: todas las opciones configuradas (como el API sin filtros)
    return _opciones_lista_desde_campos_queryset(qs)


def _buscar_campo_producto_en_formulario(empresa_id, servicio_id):
    """Campo select Producto visible en el formulario de ese servicio."""
    if not empresa_id or not servicio_id:
        return None
    campos_cfg = list(get_campos_formulario(empresa_id, servicio_id, solo_sin_producto=True))
    return _buscar_campo_en_lista(campos_cfg, _nombres_campo_producto())


def _producto_opciones_telefonia(empresa_id, servicio_id):
    """Opciones para columna Producto en plantilla/importación telefonía."""
    opciones = _resolver_opciones_producto_import(empresa_id, servicio_id)
    if opciones:
        return opciones
    campo = _buscar_campo_producto_en_formulario(empresa_id, servicio_id)
    if campo:
        return _opciones_de_campo(campo)
    return _opciones_lista_desde_campos_queryset(
        CampoForm.objects.filter(fecha_elimina__isnull=True, tipo='select').filter(_q_campo_producto())
    )


def _telefonia_opciones_por_servicio(servicio):
    """Campos y opciones del formulario para un servicio de Telefonía (ej. Populoos)."""
    if not servicio:
        return {}
    empresa_id = servicio.empresa_id
    servicio_id = servicio.id
    campos_cfg = list(get_campos_formulario(empresa_id, servicio_id))
    campo_linea_principal = _buscar_campo_en_lista(campos_cfg, ['linea principal', 'Linea Principal'])
    campo_fibra = _buscar_campo_en_lista(campos_cfg, ['fibra', 'Fibra'])
    campo_tv = _buscar_campo_en_lista(campos_cfg, ['tv', 'TV'])
    campo_linea_adicional = _buscar_campo_en_lista(
        campos_cfg, ['linea adicional', 'Linea adicional'], es_repetir_segun=True,
    )
    return {
        'campo_linea_principal': campo_linea_principal,
        'campo_fibra': campo_fibra,
        'campo_tv': campo_tv,
        'campo_linea_adicional': campo_linea_adicional,
        'nombre_linea_principal': (campo_linea_principal.nombre if campo_linea_principal else 'Línea principal'),
        'nombre_fibra': (campo_fibra.nombre if campo_fibra else 'Fibra'),
        'nombre_tv': (campo_tv.nombre if campo_tv else 'TV'),
        'nombre_linea_adicional_base': (campo_linea_adicional.nombre if campo_linea_adicional else 'Linea adicional'),
        'opciones_linea_principal': _opciones_de_campo(campo_linea_principal),
        'opciones_fibra': _opciones_de_campo(campo_fibra),
        'opciones_tv': _opciones_de_campo(campo_tv),
        'opciones_linea_adicional': _opciones_de_campo(campo_linea_adicional),
        'producto_opciones_telefonia': _producto_opciones_telefonia(empresa_id, servicio_id),
    }


def _build_telefonia_import_context():
    """Catálogos y nombres de campo para importación Telefonía."""
    ctx_base = _build_import_context()
    servicios_telefonia = list(
        ServicioModel.objects.filter(
            estado='1',
            fecha_elimina__isnull=True,
        ).filter(
            Q(empresa__nombre__iexact='Telefonía') | Q(empresa__nombre__iexact='Telefonia')
        ).select_related('empresa').order_by('nombre')
    )
    servicio_default = servicios_telefonia[0] if len(servicios_telefonia) == 1 else None
    servicios_por_nombre = {
        _norm_key(s.nombre): s for s in servicios_telefonia if _to_str(s.nombre)
    }
    opciones_servicio = _telefonia_opciones_por_servicio(servicio_default)

    return {
        **ctx_base,
        'servicios_telefonia': servicios_telefonia,
        'servicios_telefonia_por_nombre_norm': servicios_por_nombre,
        'servicio_default': servicio_default,
        'empresa_telefonia_id': servicio_default.empresa_id if servicio_default else None,
        'campo_producto': _buscar_campo_producto_en_formulario(
            servicio_default.empresa_id if servicio_default else None,
            servicio_default.id if servicio_default else None,
        ),
        **opciones_servicio,
    }


def _resolver_nombre_campo_tipo_cliente(servicio_id, producto, servicio_obj, campos_tipo_cliente_qs):
    nombre_campo_tipo = 'Tipo cliente'
    if servicio_id and servicio_obj:
        norm_tc = lambda s: (s or '').lower().replace(' ', '_')
        patrones_tc = [
            'tipo_cliente', 'tipo de cliente', 'Tipo de cliente', 'Tipo Cliente', 'tipo cliente', 'Tipo cliente',
        ]
        for c in get_campos_formulario(servicio_obj.empresa_id, servicio_id, producto or None):
            if any(norm_tc(c.nombre) == norm_tc(p) for p in patrones_tc):
                return c.nombre
    elif campos_tipo_cliente_qs.exists():
        return campos_tipo_cliente_qs.first().nombre
    return nombre_campo_tipo


def _build_duplicate_maps(rows_list):
    """Índices de fila por cuenta bancaria usada por distintos clientes en el mismo archivo."""
    cuenta_filas = defaultdict(list)
    for row_idx, row in rows_list:
        num = _to_str(row[2]) if len(row) > 2 else ''
        cuenta = _to_str(row[3]) if len(row) > 3 else ''
        if cuenta:
            cuenta_filas[cuenta.strip().lower()].append((row_idx, num.strip().lower()))
    return cuenta_filas


def _validar_cuenta_bancaria_duplicada_import(cuenta_bancaria, numero_identificacion):
    """Valida cuenta duplicada en BD para cargue masivo (sin excepción de familiar)."""
    cuenta = (cuenta_bancaria or '').strip()
    if not cuenta:
        return None
    qs = Cliente.objects.filter(
        cuenta_bancaria__iexact=cuenta,
        estado='1',
        fecha_elimina__isnull=True,
    )
    numero_id = (numero_identificacion or '').strip()
    if numero_id:
        qs = qs.exclude(numero_identificacion__iexact=numero_id)
    if qs.exists():
        return 'Ya existe un cliente con esta cuenta bancaria.'
    return None


def _nombres_campo_nif():
    return [
        'nif', 'NIF',
        'Número de Identificación Fiscal', 'Numero de Identificacion Fiscal',
        'número de identificación fiscal', 'numero de identificacion fiscal',
    ]


def _resolver_nombre_campo_nif(servicio_id, producto, servicio_obj, campos_tipo_cliente_qs=None):
    """Nombre del campo NIF configurado en el formulario (Datos base)."""
    norm_nif = lambda s: (s or '').lower().replace(' ', '_')
    patrones = _nombres_campo_nif()
    if servicio_id and servicio_obj:
        for c in get_campos_formulario(servicio_obj.empresa_id, servicio_id, producto or None):
            if any(norm_nif(c.nombre) == norm_nif(p) for p in patrones):
                return c.nombre
    q_nif = Q()
    for n in patrones:
        q_nif |= Q(nombre__iexact=n)
    campo = CampoForm.objects.filter(
        fecha_elimina__isnull=True,
    ).filter(q_nif).order_by('id').first()
    if campo:
        return campo.nombre
    return 'NIF'


def _parse_cups_row_tail(row):
    """Columnas finales del Excel CUPS; compatible con plantillas sin columna NIF."""
    if len(row) >= 14:
        return {
            'cups_luz': _to_str(row[10]),
            'cups_gas': _to_str(row[11]),
            'nif': _to_str(row[12]),
            'tipo_cliente_raw': _to_str(row[13]),
        }
    return {
        'cups_luz': _to_str(row[10]) if len(row) > 10 else '',
        'cups_gas': _to_str(row[11]) if len(row) > 11 else '',
        'nif': '',
        'tipo_cliente_raw': _to_str(row[12]) if len(row) > 12 else '',
    }


def _tipo_servicio_cups(producto, servicio):
    """Determina tipo LUZ / GAS / LUZ Y GAS según producto o nombre de servicio."""
    tipo_norm = _norm_key(producto)
    if not tipo_norm and servicio:
        tipo_norm = _norm_key(servicio.nombre)
    es_luz = tipo_norm == 'luz'
    es_gas = tipo_norm == 'gas'
    es_luz_gas = tipo_norm in ('luz gas', 'luz y gas', 'gas y luz')
    return es_luz, es_gas, es_luz_gas, tipo_norm


def _validar_cups_segun_servicio(row_idx, cups_luz, cups_gas, producto, servicio, errores):
    """Valida CUPS requeridos y no permitidos según servicio (LUZ, GAS o LUZ Y GAS)."""
    es_luz, es_gas, es_luz_gas, tipo_norm = _tipo_servicio_cups(producto, servicio)
    etiqueta = (producto or (servicio.nombre if servicio else '') or 'vacío').strip()

    if es_luz:
        if cups_gas:
            errores.append(_err(row_idx, 'CUPS GAS', 'no aplica para servicio LUZ'))
        if not cups_luz:
            errores.append(_err(row_idx, 'CUPS LUZ', 'valor vacío (obligatorio para servicio LUZ)'))
    elif es_gas:
        if cups_luz:
            errores.append(_err(row_idx, 'CUPS LUZ', 'no aplica para servicio GAS'))
        if not cups_gas:
            errores.append(_err(row_idx, 'CUPS GAS', 'valor vacío (obligatorio para servicio GAS)'))
    elif es_luz_gas:
        if not cups_luz:
            errores.append(_err(row_idx, 'CUPS LUZ', 'valor vacío (obligatorio para servicio LUZ Y GAS)'))
        if not cups_gas:
            errores.append(_err(row_idx, 'CUPS GAS', 'valor vacío (obligatorio para servicio LUZ Y GAS)'))
    else:
        if cups_luz:
            errores.append(_err(row_idx, 'CUPS LUZ', f'no aplica para servicio "{etiqueta}"'))
        if cups_gas:
            errores.append(_err(row_idx, 'CUPS GAS', f'no aplica para servicio "{etiqueta}"'))


def _relation_key(numero_key, cups_luz, cups_gas):
    return (numero_key, _norm_cups(cups_luz), _norm_cups(cups_gas))


def _ce_matches_row_cups(ce_luz, ce_gas, row_luz, row_gas):
    rl, rg = _norm_cups(row_luz), _norm_cups(row_gas)
    cl, cg = _norm_cups(ce_luz), _norm_cups(ce_gas)
    if not rl and not rg:
        return False
    if rl and cl != rl:
        return False
    if rg and cg != rg:
        return False
    return True


def _find_ce_with_matching_cups(cliente, row_luz, row_gas):
    for ce in cliente.cliente_empresas.all():
        if ce.estado != '1':
            continue
        ce_luz, ce_gas = _cups_valores_cliente_empresa(ce)
        if _ce_matches_row_cups(ce_luz, ce_gas, row_luz, row_gas):
            return ce
    return None


def _resolve_cups_field_names(ce):
    if ce:
        campos_producto_cfg = list(get_campos_formulario(
            empresa_id=ce.empresa_id,
            servicio_id=ce.servicio_id,
            producto=ce.producto,
        ))
        cups_luz_nombre = next(
            (c.nombre for c in campos_producto_cfg
             if 'cups' in _norm_key(c.nombre) and 'luz' in _norm_key(c.nombre)),
            'CUPS LUZ',
        )
        cups_gas_nombre = next(
            (c.nombre for c in campos_producto_cfg
             if 'cups' in _norm_key(c.nombre) and 'gas' in _norm_key(c.nombre)),
            'CUPS GAS',
        )
    else:
        cups_luz_nombre = 'CUPS LUZ'
        cups_gas_nombre = 'CUPS GAS'
    return cups_luz_nombre, cups_gas_nombre


def _persist_cups_on_ce(cliente, ce, spec):
    """Persiste CUPS LUZ/GAS en FormularioCliente para un ClienteEmpresa."""
    cups_luz = spec['cups_luz']
    cups_gas = spec['cups_gas']
    if not ce:
        return

    cups_luz_nombre, cups_gas_nombre = _resolve_cups_field_names(ce)

    if cups_luz:
        FormularioCliente.objects.update_or_create(
            cliente=cliente,
            cliente_empresa=ce,
            nombre_campo=cups_luz_nombre,
            defaults={'respuesta_campo': str(cups_luz), 'estado': '1'},
        )
    if cups_gas:
        FormularioCliente.objects.update_or_create(
            cliente=cliente,
            cliente_empresa=ce,
            nombre_campo=cups_gas_nombre,
            defaults={'respuesta_campo': str(cups_gas), 'estado': '1'},
        )


def _extract_tipo_cliente_from_respuestas(respuestas):
    norm = lambda s: (s or '').lower().replace(' ', '_')
    patrones = [
        'tipo_cliente', 'tipo de cliente', 'Tipo de cliente', 'Tipo Cliente', 'tipo cliente', 'Tipo cliente',
    ]
    for item in respuestas:
        nombre = (item.get('nombre_campo') or '').strip()
        if any(norm(nombre) == norm(p) for p in patrones):
            return str(item.get('respuesta_campo', '')).strip()
    return ''


def _create_cliente_empresa_for_existing(cliente, spec, user):
    """Crea ClienteEmpresa + historial + respuestas de tipo cliente para un cliente existente."""
    payload = spec['payload']
    producto = (payload.get('producto') or '').strip()
    servicio_id = payload.get('servicio_id')
    respuestas = payload.get('respuestas', [])
    tipo_cliente_val = _extract_tipo_cliente_from_respuestas(respuestas)

    servicio = ServicioModel.objects.filter(id=servicio_id).first()
    empresa_id = servicio.empresa_id if servicio else None

    ce = ClienteEmpresa.objects.create(
        cliente=cliente,
        tipo_cliente=tipo_cliente_val,
        empresa_id=empresa_id,
        servicio_id=servicio_id,
        producto=producto or '',
        formulario_id=None,
        usuario_registra=user,
    )

    HistorialEstadoVenta.objects.create(
        cliente=cliente,
        cliente_empresa=ce,
        estado='venta_iniciada',
        activo=True,
        usuario_registra=user,
    )

    for item in respuestas:
        nombre_campo = (item.get('nombre_campo') or '').strip()
        respuesta_campo = str(item.get('respuesta_campo', ''))
        if not nombre_campo:
            continue
        FormularioCliente.objects.create(
            cliente=cliente,
            cliente_empresa=ce,
            nombre_campo=nombre_campo,
            respuesta_campo=respuesta_campo,
            usuario_registra=user,
        )

    return ce


def _load_existing_clientes_by_numero(specs):
    numeros = {
        (spec['payload'].get('numero_identificacion') or '').strip()
        for spec in specs
        if (spec['payload'].get('numero_identificacion') or '').strip()
    }
    if not numeros:
        return {}

    ce_qs = ClienteEmpresa.objects.filter(estado='1').select_related(
        'empresa', 'servicio', 'servicio__empresa',
    ).prefetch_related('respuestas_formulario')
    q = Q()
    for num in numeros:
        q |= Q(numero_identificacion__iexact=num)

    clientes_map = {}
    for cliente in Cliente.objects.filter(
        q, estado='1', fecha_elimina__isnull=True,
    ).prefetch_related(Prefetch('cliente_empresas', queryset=ce_qs)):
        key = (cliente.numero_identificacion or '').strip().lower()
        if key:
            clientes_map[key] = cliente
    return clientes_map


def _validate_row(row_idx, row, ctx, request, cuenta_filas):
    """
    Valida una fila sin persistir. Devuelve (spec, errores).
    spec es None si hay errores; si no, dict listo para persistir.
    """
    errores = []

    nombre = _to_str(row[0]) if len(row) > 0 else ''
    if not nombre:
        errores.append(_err(row_idx, 'Nombre completo', 'valor vacío'))

    tipo_id_raw = _to_str(row[1]) if len(row) > 1 else ''
    tipo_id = _map_select(tipo_id_raw, ctx['tipos_identificacion'])
    if tipo_id_raw and not tipo_id:
        errores.append(_err(row_idx, 'Tipo identificación', f'valor no válido: "{tipo_id_raw}"'))

    numero_id = _to_str(row[2]) if len(row) > 2 else ''
    cuenta_bancaria = _to_str(row[3]) if len(row) > 3 else ''
    direccion = _to_str(row[4]) if len(row) > 4 else ''
    telefono = _to_str(row[5]) if len(row) > 5 else ''
    correo_electronico_o_carta = _to_str(row[6]) if len(row) > 6 else ''
    compania_ant = _to_str(row[7]) if len(row) > 7 else ''
    compania_act_raw = _to_str(row[8]) if len(row) > 8 else ''
    producto_raw = _to_str(row[9]) if len(row) > 9 else ''
    tail = _parse_cups_row_tail(row)
    cups_luz = tail['cups_luz']
    cups_gas = tail['cups_gas']
    nif = tail['nif']
    tipo_cliente_raw = tail['tipo_cliente_raw']

    servicio = None
    compania_act = ''
    if compania_act_raw:
        servicio = ctx['servicios_por_nombre_norm'].get(_norm_key(compania_act_raw))
        if not servicio:
            errores.append(_err(row_idx, 'Compañía actual', f'valor no válido: "{compania_act_raw}"'))
        else:
            compania_act = servicio.nombre or ''

    producto = ''
    if producto_raw:
        producto = _map_select(producto_raw, ctx['producto_opciones'])
        if not producto:
            errores.append(_err(row_idx, 'Producto', f'valor no válido: "{producto_raw}"'))

    tipo_cliente = ''
    if tipo_cliente_raw:
        tipo_cliente = _map_select(tipo_cliente_raw, ctx['tipo_cliente_opciones'])
        if not tipo_cliente:
            errores.append(_err(row_idx, 'Tipo cliente', f'valor no válido: "{tipo_cliente_raw}"'))

    _validar_cups_segun_servicio(row_idx, cups_luz, cups_gas, producto, servicio, errores)

    servicio_id = servicio.id if servicio else None
    srv_tc = servicio
    if servicio_id and not srv_tc:
        try:
            srv_tc = ServicioModel.objects.get(pk=servicio_id, estado='1', fecha_elimina__isnull=True)
        except ServicioModel.DoesNotExist:
            srv_tc = None

    respuestas_import = []
    if tipo_cliente:
        nombre_campo_tipo = _resolver_nombre_campo_tipo_cliente(
            servicio_id, producto, srv_tc, ctx['campos_tipo_cliente'],
        )
        respuestas_import.append({
            'nombre_campo': nombre_campo_tipo,
            'respuesta_campo': tipo_cliente,
        })
    if nif:
        nombre_campo_nif = _resolver_nombre_campo_nif(
            servicio_id, producto, srv_tc, ctx['campos_tipo_cliente'],
        )
        respuestas_import.append({
            'nombre_campo': nombre_campo_nif,
            'respuesta_campo': nif,
        })

    payload = {
        'servicio_id': servicio_id,
        'nombre': nombre,
        'tipo_identificacion': tipo_id,
        'numero_identificacion': numero_id,
        'telefono': telefono,
        'correo_electronico_o_carta': correo_electronico_o_carta,
        'direccion': direccion,
        'cuenta_bancaria': cuenta_bancaria,
        'compania_anterior': compania_ant,
        'compania_actual': compania_act,
        'producto': producto,
        'respuestas': respuestas_import,
    }

    serializer = ClienteCreateSerializer(
        data=payload,
        context={'request': request, 'importar_excel': True, 'importar_excel_upsert': True},
    )
    if not serializer.is_valid():
        _append_errores_serializer_excel(serializer.errors, row_idx, errores)

    msg_cuenta_dup = _validar_cuenta_bancaria_duplicada_import(cuenta_bancaria, numero_id)
    if msg_cuenta_dup:
        errores.append(_err(row_idx, 'Cuenta bancaria', msg_cuenta_dup))

    if cuenta_bancaria:
        kc = cuenta_bancaria.strip().lower()
        filas_misma_cuenta = cuenta_filas.get(kc) or []
        numeros_distintos = {num for _, num in filas_misma_cuenta if num}
        if len(numeros_distintos) > 1:
            todas = ', '.join(str(f) for f, _ in sorted(filas_misma_cuenta))
            errores.append(_err(
                row_idx, 'Cuenta bancaria',
                f'valor duplicado en el archivo con distintos clientes (filas: {todas}).',
            ))

    if errores:
        return None, errores

    spec = {
        'row_idx': row_idx,
        'payload': payload,
        'cups_luz': cups_luz,
        'cups_gas': cups_gas,
    }
    return spec, []


def _persist_row_after_create(cliente, spec):
    """Tras ClienteCreateSerializer.save(): CUPS en FormularioCliente."""
    cliente.creado_por_carga_masiva = True
    cliente.save(update_fields=['creado_por_carga_masiva'])

    ce = cliente.cliente_empresas.filter(estado='1').order_by('id').first()
    _persist_cups_on_ce(cliente, ce, spec)


def _get_valor_formulario_ce(ce, patrones_nombre):
    if not ce:
        return ''
    for r in ce.respuestas_formulario.all():
        if _campo_coincide_patron(r.nombre_campo, patrones_nombre):
            return _to_str(r.respuesta_campo)
    return ''


def _ce_es_ong(ce):
    nombre_emp = ''
    if getattr(ce, 'empresa', None) and ce.empresa:
        nombre_emp = ce.empresa.nombre or ''
    elif getattr(ce, 'servicio', None) and ce.servicio and getattr(ce.servicio, 'empresa', None):
        nombre_emp = ce.servicio.empresa.nombre or ''
    nk = _norm_key(nombre_emp)
    return nk == 'ong' or nk.startswith('ong ')


def _ong_firma(servicio_id, tipo_cliente):
    return (servicio_id or 0, _norm_key(tipo_cliente))


def _ong_relation_key(numero_key, firma):
    return (numero_key,) + firma


def _tipo_cliente_en_ce(ce):
    valor = _to_str(getattr(ce, 'tipo_cliente', '') or '')
    if valor:
        return valor
    patrones = [
        'tipo_cliente', 'tipo de cliente', 'Tipo de cliente', 'Tipo Cliente', 'tipo cliente', 'Tipo cliente',
    ]
    return _get_valor_formulario_ce(ce, patrones)


def _find_ce_with_matching_ong(cliente, firma):
    """ClienteEmpresa ONG ya existente con mismo servicio y tipo de cliente."""
    servicio_id, tipo_cliente_norm = firma
    for ce in cliente.cliente_empresas.all():
        if ce.estado != '1' or not _ce_es_ong(ce):
            continue
        if servicio_id and ce.servicio_id != servicio_id:
            continue
        if _norm_key(_tipo_cliente_en_ce(ce)) == tipo_cliente_norm:
            return ce
    return None


def _validar_formato_cups_valor(valor, nombre_campo, row_idx, errores):
    if not valor or not str(valor).strip():
        return
    digitos = len(re.findall(r'\d', str(valor)))
    letras = len(re.findall(r'[a-zA-Z]', str(valor)))
    if digitos < 16 or letras < 4:
        errores.append(_err(
            row_idx, nombre_campo,
            f'El campo "{nombre_campo}" (CUPS) debe tener mínimo 16 dígitos y 4 letras.',
        ))


def _build_ong_import_context():
    ctx_base = _build_import_context()
    servicios_ong = list(
        ServicioModel.objects.filter(
            estado='1',
            fecha_elimina__isnull=True,
        ).filter(
            Q(empresa__nombre__iexact='ONG'),
        ).select_related('empresa').order_by('nombre')
    )
    servicio_default = servicios_ong[0] if len(servicios_ong) == 1 else None
    return {
        **ctx_base,
        'servicios_ong': servicios_ong,
        'servicios_ong_por_nombre_norm': {
            _norm_key(s.nombre): s for s in servicios_ong if _to_str(s.nombre)
        },
        'servicio_default': servicio_default,
    }


def _validate_row_ong(row_idx, row, ctx, request, cuenta_filas):
    """ONG: solo datos base + compañía actual (como alta manual)."""
    errores = []

    nombre = _to_str(row[0]) if len(row) > 0 else ''
    if not nombre:
        errores.append(_err(row_idx, 'Nombre completo', 'valor vacío'))

    tipo_id_raw = _to_str(row[1]) if len(row) > 1 else ''
    tipo_id = _map_select(tipo_id_raw, ctx['tipos_identificacion'])
    if tipo_id_raw and not tipo_id:
        errores.append(_err(row_idx, 'Tipo identificación', f'valor no válido: "{tipo_id_raw}"'))

    numero_id = _to_str(row[2]) if len(row) > 2 else ''
    cuenta_bancaria = _to_str(row[3]) if len(row) > 3 else ''
    direccion = _to_str(row[4]) if len(row) > 4 else ''
    telefono = _to_str(row[5]) if len(row) > 5 else ''
    correo_electronico_o_carta = _to_str(row[6]) if len(row) > 6 else ''
    compania_act_raw = _to_str(row[7]) if len(row) > 7 else ''
    tipo_cliente_raw = _to_str(row[8]) if len(row) > 8 else ''

    servicios_ong = ctx.get('servicios_ong') or []
    if not servicios_ong:
        errores.append(_err(
            row_idx, 'Compañía actual',
            'No hay servicios de ONG configurados para la importación.',
        ))
        return None, errores

    servicio = None
    compania_act = ''
    if compania_act_raw:
        servicio = (ctx.get('servicios_ong_por_nombre_norm') or {}).get(_norm_key(compania_act_raw))
        if not servicio:
            errores.append(_err(row_idx, 'Compañía actual', f'valor no válido: "{compania_act_raw}"'))
        else:
            compania_act = servicio.nombre or ''
    elif len(servicios_ong) == 1:
        servicio = ctx.get('servicio_default')
        compania_act = (servicio.nombre or '') if servicio else ''
    else:
        errores.append(_err(row_idx, 'Compañía actual', 'valor vacío (indique el servicio ONG)'))

    if not servicio:
        return None, errores

    servicio_id = servicio.id if servicio else None
    srv_tc = servicio

    tipo_cliente = ''
    if tipo_cliente_raw:
        tipo_cliente = _map_select(tipo_cliente_raw, ctx['tipo_cliente_opciones'])
        if not tipo_cliente:
            errores.append(_err(row_idx, 'Tipo cliente', f'valor no válido: "{tipo_cliente_raw}"'))
    elif ctx.get('tipo_cliente_opciones'):
        errores.append(_err(row_idx, 'Tipo cliente', 'valor vacío'))

    respuestas_import = []
    if tipo_cliente:
        nombre_campo_tipo = _resolver_nombre_campo_tipo_cliente(
            servicio_id, '', srv_tc, ctx['campos_tipo_cliente'],
        )
        respuestas_import.append({
            'nombre_campo': nombre_campo_tipo,
            'respuesta_campo': tipo_cliente,
        })

    if errores:
        return None, errores

    payload = {
        'servicio_id': servicio_id,
        'nombre': nombre,
        'tipo_identificacion': tipo_id,
        'numero_identificacion': numero_id,
        'telefono': telefono,
        'correo_electronico_o_carta': correo_electronico_o_carta,
        'direccion': direccion,
        'cuenta_bancaria': cuenta_bancaria,
        'compania_anterior': '',
        'compania_actual': compania_act or (servicio.nombre if servicio else ''),
        'producto': '',
        'respuestas': respuestas_import,
    }

    serializer = ClienteCreateSerializer(
        data=payload,
        context={'request': request, 'importar_excel': True, 'importar_excel_upsert': True},
    )
    if not serializer.is_valid():
        _append_errores_serializer_excel(serializer.errors, row_idx, errores)

    msg_cuenta_dup = _validar_cuenta_bancaria_duplicada_import(cuenta_bancaria, numero_id)
    if msg_cuenta_dup:
        errores.append(_err(row_idx, 'Cuenta bancaria', msg_cuenta_dup))

    if cuenta_bancaria:
        kc = cuenta_bancaria.strip().lower()
        filas_misma_cuenta = cuenta_filas.get(kc) or []
        numeros_distintos = {num for _, num in filas_misma_cuenta if num}
        if len(numeros_distintos) > 1:
            todas = ', '.join(str(f) for f, _ in sorted(filas_misma_cuenta))
            errores.append(_err(
                row_idx, 'Cuenta bancaria',
                f'valor duplicado en el archivo con distintos clientes (filas: {todas}).',
            ))

    if errores:
        return None, errores

    return {
        'row_idx': row_idx,
        'payload': payload,
        'servicio_id': servicio_id,
        'tipo_cliente': tipo_cliente,
        'ong_firma': _ong_firma(servicio_id, tipo_cliente),
    }, []


def _persist_row_after_create_ong(cliente, spec):
    cliente.creado_por_carga_masiva = True
    cliente.save(update_fields=['creado_por_carga_masiva'])


def _ce_es_telefonia(ce):
    nombre_emp = ''
    if getattr(ce, 'empresa', None) and ce.empresa:
        nombre_emp = ce.empresa.nombre or ''
    elif getattr(ce, 'servicio', None) and ce.servicio and getattr(ce.servicio, 'empresa', None):
        nombre_emp = ce.servicio.empresa.nombre or ''
    return 'telefon' in _norm_key(nombre_emp)


def _lineas_adicionales_firma(lineas_list):
    pairs = []
    for item in lineas_list or []:
        v = _norm_key(item.get('valor', ''))
        if v:
            pairs.append((item.get('indice') or 0, v))
    return tuple(sorted(pairs))


def _telefonia_firma(servicio_id, linea_principal, fibra, tv, lineas_adicionales):
    """Identifica un producto/servicio de telefonía (como CUPS luz+gas)."""
    return (
        servicio_id or 0,
        _norm_key(linea_principal),
        _norm_key(fibra),
        _norm_key(tv),
        _lineas_adicionales_firma(lineas_adicionales),
    )


def _telefonia_relation_key(numero_key, firma):
    return (numero_key,) + firma


def _lineas_adicionales_desde_ce(ce, nombre_base_la):
    lineas = []
    base_norm = _norm_key((nombre_base_la or 'Linea adicional').replace('(x)', '').replace('($)', ''))
    for r in ce.respuestas_formulario.all():
        n = (r.nombre_campo or '').strip()
        if base_norm not in _norm_key(n):
            continue
        m = re.search(r'\((\d+)\)\s*$', n)
        if not m:
            continue
        valor = _to_str(r.respuesta_campo)
        if valor:
            lineas.append({'indice': int(m.group(1)), 'valor': valor})
    return lineas


def _ce_firma_telefonia_desde_formulario(ce, telefonia_ctx):
    tctx = telefonia_ctx or {}
    lp = _get_valor_formulario_ce(
        ce, [tctx.get('nombre_linea_principal'), 'linea principal', 'Linea Principal'],
    )
    fibra = _get_valor_formulario_ce(ce, [tctx.get('nombre_fibra'), 'fibra', 'Fibra'])
    tv = _get_valor_formulario_ce(ce, [tctx.get('nombre_tv'), 'tv', 'TV'])
    lineas = _lineas_adicionales_desde_ce(ce, tctx.get('nombre_linea_adicional_base'))
    return _telefonia_firma(ce.servicio_id, lp, fibra, tv, lineas)


def _find_ce_with_matching_telefonia(cliente, firma, telefonia_ctx):
    """ClienteEmpresa de telefonía con la misma combinación de campos que la fila."""
    for ce in cliente.cliente_empresas.all():
        if ce.estado != '1' or not _ce_es_telefonia(ce):
            continue
        if _ce_firma_telefonia_desde_formulario(ce, telefonia_ctx) == firma:
            return ce
    return None


def _validate_row_telefonia(row_idx, row, ctx, request, cuenta_filas):
    errores = []

    nombre = _to_str(row[0]) if len(row) > 0 else ''
    if not nombre:
        errores.append(_err(row_idx, 'Nombre completo', 'valor vacío'))

    tipo_id_raw = _to_str(row[1]) if len(row) > 1 else ''
    tipo_id = _map_select(tipo_id_raw, ctx['tipos_identificacion'])
    if tipo_id_raw and not tipo_id:
        errores.append(_err(row_idx, 'Tipo identificación', f'valor no válido: "{tipo_id_raw}"'))

    numero_id = _to_str(row[2]) if len(row) > 2 else ''
    cuenta_bancaria = _to_str(row[3]) if len(row) > 3 else ''
    direccion = _to_str(row[4]) if len(row) > 4 else ''
    telefono = _to_str(row[5]) if len(row) > 5 else ''
    correo_electronico_o_carta = _to_str(row[6]) if len(row) > 6 else ''
    compania_act_raw = _to_str(row[7]) if len(row) > 7 else ''
    tipo_cliente_raw = _to_str(row[8]) if len(row) > 8 else ''
    linea_principal_raw = _to_str(row[9]) if len(row) > 9 else ''
    fibra_raw = _to_str(row[10]) if len(row) > 10 else ''
    tv_raw = _to_str(row[11]) if len(row) > 11 else ''

    servicios_tf = ctx.get('servicios_telefonia') or []
    if not servicios_tf:
        errores.append(_err(
            row_idx, 'Compañía actual',
            'No hay servicios de Telefonía configurados para la importación.',
        ))
        return None, errores

    servicio = None
    compania_act = ''
    if compania_act_raw:
        servicio = (ctx.get('servicios_telefonia_por_nombre_norm') or {}).get(_norm_key(compania_act_raw))
        if not servicio:
            errores.append(_err(row_idx, 'Compañía actual', f'valor no válido: "{compania_act_raw}"'))
        else:
            compania_act = servicio.nombre or ''
    elif len(servicios_tf) == 1:
        servicio = ctx.get('servicio_default')
        compania_act = (servicio.nombre or '') if servicio else ''
    else:
        errores.append(_err(row_idx, 'Compañía actual', 'valor vacío (indique el servicio, ej. Populoos)'))

    if errores:
        return None, errores

    row_ctx = {**ctx, **_telefonia_opciones_por_servicio(servicio)}
    producto = ''

    tipo_cliente = ''
    if tipo_cliente_raw:
        tipo_cliente = _map_select(tipo_cliente_raw, ctx['tipo_cliente_opciones'])
        if not tipo_cliente:
            errores.append(_err(row_idx, 'Tipo cliente', f'valor no válido: "{tipo_cliente_raw}"'))

    linea_principal = ''
    if linea_principal_raw:
        linea_principal = _map_select(linea_principal_raw, row_ctx['opciones_linea_principal'])
        if not linea_principal:
            errores.append(_err(row_idx, 'Línea principal', f'valor no válido: "{linea_principal_raw}"'))
    elif row_ctx.get('campo_linea_principal') and row_ctx['campo_linea_principal'].requerido:
        errores.append(_err(row_idx, 'Línea principal', 'valor vacío'))

    fibra = ''
    if fibra_raw:
        fibra = _map_select(fibra_raw, row_ctx['opciones_fibra'])
        if not fibra:
            errores.append(_err(row_idx, 'Fibra', f'valor no válido: "{fibra_raw}"'))
    elif row_ctx.get('campo_fibra') and row_ctx['campo_fibra'].requerido:
        errores.append(_err(row_idx, 'Fibra', 'valor vacío'))

    tv = ''
    if tv_raw:
        tv = _map_select(tv_raw, row_ctx['opciones_tv'])
        if not tv:
            errores.append(_err(row_idx, 'TV', f'valor no válido: "{tv_raw}"'))

    lineas_adicionales = []
    nombre_base_la = row_ctx['nombre_linea_adicional_base']
    opciones_la = row_ctx['opciones_linea_adicional']
    for i in range(1, TELEFONIA_MAX_LINEAS_ADICIONALES + 1):
        col_idx = 11 + i
        col_name = f'Línea adicional {i}'
        raw = _to_str(row[col_idx]) if len(row) > col_idx else ''
        if not raw:
            continue
        valor = _map_select(raw, opciones_la)
        if not valor:
            errores.append(_err(row_idx, col_name, f'valor no válido: "{raw}"'))
        else:
            lineas_adicionales.append({
                'indice': i,
                'columna': col_name,
                'nombre_campo': _nombre_linea_adicional_indice(nombre_base_la, i),
                'valor': valor,
            })

    servicio_id = servicio.id
    srv_tc = servicio
    respuestas_import = []

    if tipo_cliente:
        nombre_campo_tipo = _resolver_nombre_campo_tipo_cliente(
            servicio_id, producto, srv_tc, ctx['campos_tipo_cliente'],
        )
        respuestas_import.append({
            'nombre_campo': nombre_campo_tipo,
            'respuesta_campo': tipo_cliente,
        })

    if linea_principal:
        respuestas_import.append({
            'nombre_campo': row_ctx['nombre_linea_principal'],
            'respuesta_campo': linea_principal,
        })
    if fibra:
        respuestas_import.append({
            'nombre_campo': row_ctx['nombre_fibra'],
            'respuesta_campo': fibra,
        })
    if tv:
        respuestas_import.append({
            'nombre_campo': row_ctx['nombre_tv'],
            'respuesta_campo': tv,
        })
    for item in lineas_adicionales:
        respuestas_import.append({
            'nombre_campo': item['nombre_campo'],
            'respuesta_campo': item['valor'],
        })

    payload = {
        'servicio_id': servicio_id,
        'nombre': nombre,
        'tipo_identificacion': tipo_id,
        'numero_identificacion': numero_id,
        'telefono': telefono,
        'correo_electronico_o_carta': correo_electronico_o_carta,
        'direccion': direccion,
        'cuenta_bancaria': cuenta_bancaria,
        'compania_anterior': '',
        'compania_actual': compania_act or (servicio.nombre or ''),
        'producto': producto,
        'respuestas': respuestas_import,
    }

    serializer = ClienteCreateSerializer(
        data=payload,
        context={'request': request, 'importar_excel': True, 'importar_excel_upsert': True},
    )
    if not serializer.is_valid():
        _append_errores_serializer_excel(serializer.errors, row_idx, errores)

    msg_cuenta_dup = _validar_cuenta_bancaria_duplicada_import(cuenta_bancaria, numero_id)
    if msg_cuenta_dup:
        errores.append(_err(row_idx, 'Cuenta bancaria', msg_cuenta_dup))

    if cuenta_bancaria:
        kc = cuenta_bancaria.strip().lower()
        filas_misma_cuenta = cuenta_filas.get(kc) or []
        numeros_distintos = {num for _, num in filas_misma_cuenta if num}
        if len(numeros_distintos) > 1:
            todas = ', '.join(str(f) for f, _ in sorted(filas_misma_cuenta))
            errores.append(_err(
                row_idx, 'Cuenta bancaria',
                f'valor duplicado en el archivo con distintos clientes (filas: {todas}).',
            ))

    if errores:
        return None, errores

    telefonia_ctx = {
        'nombre_linea_principal': row_ctx['nombre_linea_principal'],
        'nombre_fibra': row_ctx['nombre_fibra'],
        'nombre_tv': row_ctx['nombre_tv'],
        'nombre_linea_adicional_base': row_ctx['nombre_linea_adicional_base'],
    }
    spec = {
        'row_idx': row_idx,
        'payload': payload,
        'linea_principal': linea_principal,
        'fibra': fibra,
        'tv': tv,
        'lineas_adicionales': lineas_adicionales,
        'servicio_id': servicio_id,
        'telefonia_ctx': telefonia_ctx,
        'telefonia_firma': _telefonia_firma(
            servicio_id, linea_principal, fibra, tv, lineas_adicionales,
        ),
        'lineas_adicionales_count': len(lineas_adicionales),
    }
    return spec, []


def _persist_row_after_create_telefonia(cliente, spec):
    cliente.creado_por_carga_masiva = True
    cliente.save(update_fields=['creado_por_carga_masiva'])


def _run_excel_import_cups(request, archivo):
    """
    Fase 1: validar todas las filas.
    Fase 2: si no hay errores, persistir en una sola transacción atómica (upsert CUPS).
    """
    try:
        wb = load_workbook(archivo, read_only=True, data_only=True)
        ws = wb.active
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Archivo', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }

    ctx = _build_import_context()
    rows_list = []
    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or all(cell is None or str(cell).strip() == '' for cell in row):
            continue
        rows_list.append((row_idx, row))

    cuenta_filas = _build_duplicate_maps(rows_list)

    all_errors = []
    specs = []

    for row_idx, row in rows_list:
        spec, row_errors = _validate_row(row_idx, row, ctx, request, cuenta_filas)
        all_errors.extend(row_errors)
        if spec:
            specs.append(spec)

    wb.close()

    if all_errors:
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': all_errors,
                'errores': [e['texto'] for e in all_errors],
            },
        }

    def _flatten_drf_errors(detail):
        if detail is None:
            return 'Error de validación'
        if isinstance(detail, (list, tuple)):
            return '; '.join(_flatten_drf_errors(x) for x in detail)
        if isinstance(detail, dict):
            return '; '.join(f'{k}: {_flatten_drf_errors(v)}' for k, v in detail.items())
        return str(detail)

    clientes_nuevos_creados = 0
    cups_nuevos_asociados = 0
    relaciones_cliente_cups_ya_existentes = 0
    clientes_ya_existentes_ids = set()
    total_filas_procesadas = len(specs)

    try:
        with transaction.atomic():
            clientes_map = _load_existing_clientes_by_numero(specs)
            initial_existing_ids = {c.id for c in clientes_map.values()}
            relaciones_en_import = set()

            for spec in specs:
                row_idx = spec.get('row_idx')
                payload = spec['payload']
                numero_key = (payload.get('numero_identificacion') or '').strip().lower()
                cups_luz = spec['cups_luz']
                cups_gas = spec['cups_gas']
                cliente = clientes_map.get(numero_key) if numero_key else None
                rel_key = _relation_key(numero_key, cups_luz, cups_gas)

                try:
                    if rel_key in relaciones_en_import:
                        continue

                    if cliente:
                        if cliente.id in initial_existing_ids:
                            clientes_ya_existentes_ids.add(cliente.id)

                        ce_match = _find_ce_with_matching_cups(cliente, cups_luz, cups_gas)
                        if ce_match:
                            relaciones_en_import.add(rel_key)
                            relaciones_cliente_cups_ya_existentes += 1
                            continue

                        ce = _create_cliente_empresa_for_existing(cliente, spec, request.user)
                        _persist_cups_on_ce(cliente, ce, spec)
                        relaciones_en_import.add(rel_key)
                        cups_nuevos_asociados += _count_cups_en_fila(cups_luz, cups_gas)
                        continue

                    ser = ClienteCreateSerializer(
                        data=payload,
                        context={
                            'request': request,
                            'importar_excel': True,
                            'importar_excel_upsert': True,
                        },
                    )
                    ser.is_valid(raise_exception=True)
                    cliente = ser.save()
                    _persist_row_after_create(cliente, spec)
                    clientes_nuevos_creados += 1
                    cups_nuevos_asociados += _count_cups_en_fila(cups_luz, cups_gas)
                    relaciones_en_import.add(rel_key)
                    if numero_key:
                        clientes_map[numero_key] = cliente

                except DRFValidationError as e:
                    detalle = getattr(e, 'detail', e)
                    fila_errores = []
                    if isinstance(detalle, dict):
                        _append_errores_serializer_excel(detalle, row_idx, fila_errores)
                    elif isinstance(detalle, (list, tuple)):
                        for item in detalle:
                            msg = str(item)
                            fila_errores.append(
                                _err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)
                            )
                    if not fila_errores:
                        msg = _flatten_drf_errors(detalle)
                        fila_errores = [_err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)]
                    transaction.set_rollback(True)
                    raise ExcelImportPersistError(fila_errores) from e
    except ExcelImportPersistError as e:
        items = e.errores_items
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': items,
                'errores': [x['texto'] for x in items],
            },
        }
    except IntegrityError as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Base de datos', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': [err_item],
                'errores': [msg],
            },
        }
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Sistema', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 500,
            'body': {
                'success': False,
                'errors': [err_item],
                'errores': [msg],
            },
        }

    resumen = {
        'clientes_nuevos_creados': clientes_nuevos_creados,
        'cups_nuevos_asociados': cups_nuevos_asociados,
        'clientes_ya_existentes_encontrados': len(clientes_ya_existentes_ids),
        'relaciones_cliente_cups_ya_existentes': relaciones_cliente_cups_ya_existentes,
        'total_filas_procesadas': total_filas_procesadas,
    }

    return {
        'http_status': 200,
        'body': {
            'success': True,
            'creados': clientes_nuevos_creados,
            'mensaje': (
                f'Importación completada: {clientes_nuevos_creados} cliente(s) nuevo(s), '
                f'{cups_nuevos_asociados} CUPS asociado(s).'
            ),
            'resumen': resumen,
        },
    }


def _run_excel_import_telefonia(request, archivo):
    """Importación masiva Telefonía: validación global + persistencia atómica."""
    try:
        wb = load_workbook(archivo, read_only=True, data_only=True)
        ws = wb.active
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Archivo', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }

    ctx = _build_telefonia_import_context()
    rows_list = []
    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or all(cell is None or str(cell).strip() == '' for cell in row):
            continue
        rows_list.append((row_idx, row))

    cuenta_filas = _build_duplicate_maps(rows_list)
    all_errors = []
    specs = []

    for row_idx, row in rows_list:
        spec, row_errors = _validate_row_telefonia(row_idx, row, ctx, request, cuenta_filas)
        all_errors.extend(row_errors)
        if spec:
            specs.append(spec)

    wb.close()

    if all_errors:
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': all_errors,
                'errores': [e['texto'] for e in all_errors],
            },
        }

    def _flatten_drf_errors(detail):
        if detail is None:
            return 'Error de validación'
        if isinstance(detail, (list, tuple)):
            return '; '.join(_flatten_drf_errors(x) for x in detail)
        if isinstance(detail, dict):
            return '; '.join(f'{k}: {_flatten_drf_errors(v)}' for k, v in detail.items())
        return str(detail)

    clientes_nuevos_creados = 0
    productos_nuevos_asociados = 0
    relaciones_ya_existentes = 0
    clientes_ya_existentes_ids = set()
    total_filas_procesadas = len(specs)

    try:
        with transaction.atomic():
            clientes_map = _load_existing_clientes_by_numero(specs)
            initial_existing_ids = {c.id for c in clientes_map.values()}
            relaciones_en_import = set()

            for spec in specs:
                row_idx = spec.get('row_idx')
                payload = spec['payload']
                numero_key = (payload.get('numero_identificacion') or '').strip().lower()
                firma = spec['telefonia_firma']
                telefonia_ctx = spec['telefonia_ctx']
                cliente = clientes_map.get(numero_key) if numero_key else None
                rel_key = _telefonia_relation_key(numero_key, firma)

                try:
                    if rel_key in relaciones_en_import:
                        continue

                    if cliente:
                        if cliente.id in initial_existing_ids:
                            clientes_ya_existentes_ids.add(cliente.id)

                        ce_match = _find_ce_with_matching_telefonia(
                            cliente, firma, telefonia_ctx,
                        )
                        if ce_match:
                            relaciones_en_import.add(rel_key)
                            relaciones_ya_existentes += 1
                            continue

                        _create_cliente_empresa_for_existing(cliente, spec, request.user)
                        relaciones_en_import.add(rel_key)
                        productos_nuevos_asociados += 1
                        continue

                    ser = ClienteCreateSerializer(
                        data=payload,
                        context={
                            'request': request,
                            'importar_excel': True,
                            'importar_excel_upsert': True,
                        },
                    )
                    ser.is_valid(raise_exception=True)
                    cliente = ser.save()
                    _persist_row_after_create_telefonia(cliente, spec)
                    clientes_nuevos_creados += 1
                    productos_nuevos_asociados += 1
                    relaciones_en_import.add(rel_key)
                    if numero_key:
                        clientes_map[numero_key] = cliente

                except DRFValidationError as e:
                    detalle = getattr(e, 'detail', e)
                    fila_errores = []
                    if isinstance(detalle, dict):
                        _append_errores_serializer_excel(detalle, row_idx, fila_errores)
                    elif isinstance(detalle, (list, tuple)):
                        for item in detalle:
                            msg = str(item)
                            fila_errores.append(
                                _err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)
                            )
                    if not fila_errores:
                        msg = _flatten_drf_errors(detalle)
                        fila_errores = [_err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)]
                    transaction.set_rollback(True)
                    raise ExcelImportPersistError(fila_errores) from e
    except ExcelImportPersistError as e:
        items = e.errores_items
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': items,
                'errores': [x['texto'] for x in items],
            },
        }
    except IntegrityError as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Base de datos', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Sistema', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 500,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }

    resumen = {
        'clientes_nuevos_creados': clientes_nuevos_creados,
        'productos_nuevos_asociados': productos_nuevos_asociados,
        'cups_nuevos_asociados': productos_nuevos_asociados,
        'clientes_ya_existentes_encontrados': len(clientes_ya_existentes_ids),
        'relaciones_cliente_producto_ya_existentes': relaciones_ya_existentes,
        'relaciones_cliente_cups_ya_existentes': relaciones_ya_existentes,
        'total_filas_procesadas': total_filas_procesadas,
        'tipo_importacion': TIPO_IMPORT_TELEFONIA,
    }

    return {
        'http_status': 200,
        'body': {
            'success': True,
            'creados': clientes_nuevos_creados,
            'mensaje': (
                f'Importación completada: {clientes_nuevos_creados} cliente(s) nuevo(s), '
                f'{productos_nuevos_asociados} producto(s) de telefonía asociado(s).'
            ),
            'resumen': resumen,
        },
    }


def _run_excel_import_ong(request, archivo):
    """Importación masiva ONG: solo datos base; upsert por persona + servicio ONG."""
    try:
        wb = load_workbook(archivo, read_only=True, data_only=True)
        ws = wb.active
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Archivo', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }

    ctx = _build_ong_import_context()
    rows_list = []
    for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if not row or all(cell is None or str(cell).strip() == '' for cell in row):
            continue
        rows_list.append((row_idx, row))

    cuenta_filas = _build_duplicate_maps(rows_list)
    all_errors = []
    specs = []

    for row_idx, row in rows_list:
        spec, row_errors = _validate_row_ong(row_idx, row, ctx, request, cuenta_filas)
        all_errors.extend(row_errors)
        if spec:
            specs.append(spec)

    wb.close()

    if all_errors:
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': all_errors,
                'errores': [e['texto'] for e in all_errors],
            },
        }

    def _flatten_drf_errors(detail):
        if detail is None:
            return 'Error de validación'
        if isinstance(detail, (list, tuple)):
            return '; '.join(_flatten_drf_errors(x) for x in detail)
        if isinstance(detail, dict):
            return '; '.join(f'{k}: {_flatten_drf_errors(v)}' for k, v in detail.items())
        return str(detail)

    clientes_nuevos_creados = 0
    productos_nuevos_asociados = 0
    relaciones_ya_existentes = 0
    clientes_ya_existentes_ids = set()
    total_filas_procesadas = len(specs)

    try:
        with transaction.atomic():
            clientes_map = _load_existing_clientes_by_numero(specs)
            initial_existing_ids = {c.id for c in clientes_map.values()}
            relaciones_en_import = set()

            for spec in specs:
                row_idx = spec.get('row_idx')
                payload = spec['payload']
                numero_key = (payload.get('numero_identificacion') or '').strip().lower()
                firma = spec['ong_firma']
                cliente = clientes_map.get(numero_key) if numero_key else None
                rel_key = _ong_relation_key(numero_key, firma)

                try:
                    if rel_key in relaciones_en_import:
                        continue

                    if cliente:
                        if cliente.id in initial_existing_ids:
                            clientes_ya_existentes_ids.add(cliente.id)

                        ce_match = _find_ce_with_matching_ong(cliente, firma)
                        if ce_match:
                            relaciones_en_import.add(rel_key)
                            relaciones_ya_existentes += 1
                            continue

                        _create_cliente_empresa_for_existing(cliente, spec, request.user)
                        relaciones_en_import.add(rel_key)
                        productos_nuevos_asociados += 1
                        continue

                    ser = ClienteCreateSerializer(
                        data=payload,
                        context={
                            'request': request,
                            'importar_excel': True,
                            'importar_excel_upsert': True,
                        },
                    )
                    ser.is_valid(raise_exception=True)
                    cliente = ser.save()
                    _persist_row_after_create_ong(cliente, spec)
                    clientes_nuevos_creados += 1
                    productos_nuevos_asociados += 1
                    relaciones_en_import.add(rel_key)
                    if numero_key:
                        clientes_map[numero_key] = cliente

                except DRFValidationError as e:
                    detalle = getattr(e, 'detail', e)
                    fila_errores = []
                    if isinstance(detalle, dict):
                        _append_errores_serializer_excel(detalle, row_idx, fila_errores)
                    elif isinstance(detalle, (list, tuple)):
                        for item in detalle:
                            msg = str(item)
                            fila_errores.append(
                                _err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)
                            )
                    if not fila_errores:
                        msg = _flatten_drf_errors(detalle)
                        fila_errores = [_err(row_idx, _infer_columna_excel_desde_mensaje(msg), msg)]
                    transaction.set_rollback(True)
                    raise ExcelImportPersistError(fila_errores) from e
    except ExcelImportPersistError as e:
        items = e.errores_items
        return {
            'http_status': 400,
            'body': {
                'success': False,
                'errors': items,
                'errores': [x['texto'] for x in items],
            },
        }
    except IntegrityError as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Base de datos', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 400,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }
    except Exception as e:
        msg = str(e)
        err_item = {'fila': None, 'columna': 'Sistema', 'mensaje': msg, 'texto': msg}
        return {
            'http_status': 500,
            'body': {'success': False, 'errors': [err_item], 'errores': [msg]},
        }

    resumen = {
        'clientes_nuevos_creados': clientes_nuevos_creados,
        'productos_nuevos_asociados': productos_nuevos_asociados,
        'cups_nuevos_asociados': productos_nuevos_asociados,
        'clientes_ya_existentes_encontrados': len(clientes_ya_existentes_ids),
        'relaciones_cliente_producto_ya_existentes': relaciones_ya_existentes,
        'relaciones_cliente_cups_ya_existentes': relaciones_ya_existentes,
        'total_filas_procesadas': total_filas_procesadas,
        'tipo_importacion': TIPO_IMPORT_ONG,
    }

    return {
        'http_status': 200,
        'body': {
            'success': True,
            'creados': clientes_nuevos_creados,
            'mensaje': (
                f'Importación completada: {clientes_nuevos_creados} cliente(s) nuevo(s), '
                f'{productos_nuevos_asociados} registro(s) ONG asociado(s).'
            ),
            'resumen': resumen,
        },
    }


def run_excel_import(request, archivo, tipo=TIPO_IMPORT_CUPS):
    tipo_norm = (tipo or TIPO_IMPORT_CUPS).lower()
    if tipo_norm == TIPO_IMPORT_TELEFONIA:
        return _run_excel_import_telefonia(request, archivo)
    if tipo_norm == TIPO_IMPORT_ONG:
        return _run_excel_import_ong(request, archivo)
    return _run_excel_import_cups(request, archivo)


def build_plantilla_excel(tipo=TIPO_IMPORT_CUPS):
    """Genera bytes del Excel de plantilla según tipo de importación."""
    from apps.core.choices import TIPO_IDENTIFICACION

    wb = Workbook()
    ws = wb.active
    ws.title = 'Clientes'

    header_fill = PatternFill(start_color='1e3a5f', end_color='1e3a5f', fill_type='solid')
    header_font = Font(bold=True, color='FFFFFF', size=11)
    thin_border = Border(
        left=Side(style='thin'),
        right=Side(style='thin'),
        top=Side(style='thin'),
        bottom=Side(style='thin'),
    )

    if (tipo or TIPO_IMPORT_CUPS).lower() == TIPO_IMPORT_TELEFONIA:
        headers = TELEFONIA_HEADERS
        ctx = _build_telefonia_import_context()
        ws.append(headers)
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = thin_border

        servicio_ejemplo = ctx.get('servicio_default')
        nombre_servicio_ej = (servicio_ejemplo.nombre or '') if servicio_ejemplo else ''
        ws.append([
            'Juan Pérez', 'DNI', '12345678A', 'ES12 3456 7890 1234 5678 90',
            'Calle Ejemplo 123', '600123456', 'ejemplo@correo.com',
            nombre_servicio_ej,
            (ctx['tipo_cliente_opciones'][0] if ctx['tipo_cliente_opciones'] else ''),
            (ctx['opciones_linea_principal'][0] if ctx.get('opciones_linea_principal') else ''),
            (ctx['opciones_fibra'][0] if ctx.get('opciones_fibra') else ''),
            (ctx['opciones_tv'][0] if ctx.get('opciones_tv') else ''),
            *([''] * TELEFONIA_MAX_LINEAS_ADICIONALES),
        ])

        ws_opciones = wb.create_sheet('Opciones', 1)
        ws_opciones['A1'] = 'Tipo identificación'
        for i, (val, _) in enumerate(TIPO_IDENTIFICACION, start=2):
            ws_opciones.cell(row=i, column=1, value=val)

        ws_opciones['B1'] = 'Compañías telefonía'
        servicios_tf = ctx.get('servicios_telefonia') or []
        for i, s in enumerate(servicios_tf, start=2):
            ws_opciones.cell(row=i, column=2, value=s.nombre or '')

        col_opc = 3
        opciones_map = [
            ('Tipo cliente', ctx.get('tipo_cliente_opciones') or []),
            ('Línea principal', ctx.get('opciones_linea_principal') or []),
            ('Fibra', ctx.get('opciones_fibra') or []),
            ('TV', ctx.get('opciones_tv') or []),
            ('Línea adicional', ctx.get('opciones_linea_adicional') or []),
        ]
        col_refs = {}
        for titulo, opciones in opciones_map:
            if not opciones:
                continue
            ws_opciones.cell(row=1, column=col_opc, value=titulo)
            for i, v in enumerate(opciones, start=2):
                ws_opciones.cell(row=i, column=col_opc, value=v)
            col_letter = ws_opciones.cell(row=1, column=col_opc).column_letter
            col_refs[titulo] = (col_letter, len(opciones) + 1)
            col_opc += 2

        tipo_opts = ','.join(v[0] for v in TIPO_IDENTIFICACION)
        dv_tipo = DataValidation(type='list', formula1=f'"{tipo_opts}"', allow_blank=True)
        dv_tipo.add('B2:B1000')
        ws.add_data_validation(dv_tipo)

        if servicios_tf:
            n_serv_tf = len(servicios_tf) + 1
            dv_comp_tf = DataValidation(
                type='list',
                formula1=f"Opciones!$B$2:$B${n_serv_tf}",
                allow_blank=len(servicios_tf) == 1,
            )
            dv_comp_tf.add('H2:H1000')
            ws.add_data_validation(dv_comp_tf)

        col_validations = [
            ('Tipo cliente', 'I'),
            ('Línea principal', 'J'),
            ('Fibra', 'K'),
            ('TV', 'L'),
        ]
        for titulo, col_letter in col_validations:
            ref = col_refs.get(titulo)
            if ref:
                col_l, n_rows = ref
                dv = DataValidation(
                    type='list',
                    formula1=f"Opciones!${col_l}$2:${col_l}${n_rows}",
                    allow_blank=True,
                )
                dv.add(f'{col_letter}2:{col_letter}1000')
                ws.add_data_validation(dv)

        ref_la = col_refs.get('Línea adicional')
        if ref_la:
            col_l, n_rows = ref_la
            for col_letter in ['M', 'N', 'O', 'P', 'Q', 'R', 'S', 'T', 'U', 'V']:
                dv_la = DataValidation(
                    type='list',
                    formula1=f"Opciones!${col_l}$2:${col_l}${n_rows}",
                    allow_blank=True,
                )
                dv_la.add(f'{col_letter}2:{col_letter}1000')
                ws.add_data_validation(dv_la)

        column_widths = [22, 18, 18, 28, 28, 14, 24, 22, 18, 18, 14, 12] + [18] * TELEFONIA_MAX_LINEAS_ADICIONALES
        filename = 'plantilla_importar_telefonia.xlsx'
    elif (tipo or TIPO_IMPORT_CUPS).lower() == TIPO_IMPORT_ONG:
        headers = ONG_HEADERS
        ctx = _build_ong_import_context()
        ws.append(headers)
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = thin_border

        servicio_ejemplo = ctx.get('servicio_default')
        nombre_servicio_ej = (servicio_ejemplo.nombre or '') if servicio_ejemplo else ''
        ws.append([
            'Juan Pérez', 'DNI', '12345678A', 'ES12 3456 7890 1234 5678 90',
            'Calle Ejemplo 123', '600123456', 'ejemplo@correo.com',
            nombre_servicio_ej,
            (ctx['tipo_cliente_opciones'][0] if ctx.get('tipo_cliente_opciones') else ''),
        ])

        ws_opciones = wb.create_sheet('Opciones', 1)
        ws_opciones['A1'] = 'Tipo identificación'
        for i, (val, _) in enumerate(TIPO_IDENTIFICACION, start=2):
            ws_opciones.cell(row=i, column=1, value=val)

        ws_opciones['B1'] = 'Compañías ONG'
        servicios_ong = ctx.get('servicios_ong') or []
        for i, s in enumerate(servicios_ong, start=2):
            ws_opciones.cell(row=i, column=2, value=s.nombre or '')

        tipo_cliente_opciones = ctx.get('tipo_cliente_opciones') or []
        if tipo_cliente_opciones:
            ws_opciones['D1'] = 'Tipo cliente'
            for i, v in enumerate(tipo_cliente_opciones, start=2):
                ws_opciones.cell(row=i, column=4, value=v)

        tipo_opts = ','.join(v[0] for v in TIPO_IDENTIFICACION)
        dv_tipo = DataValidation(type='list', formula1=f'"{tipo_opts}"', allow_blank=True)
        dv_tipo.add('B2:B1000')
        ws.add_data_validation(dv_tipo)

        if servicios_ong:
            n_serv_ong = len(servicios_ong) + 1
            dv_comp_ong = DataValidation(
                type='list',
                formula1=f"Opciones!$B$2:$B${n_serv_ong}",
                allow_blank=len(servicios_ong) == 1,
            )
            dv_comp_ong.add('H2:H1000')
            ws.add_data_validation(dv_comp_ong)

        if tipo_cliente_opciones:
            n_tc = len(tipo_cliente_opciones) + 1
            dv_tc = DataValidation(
                type='list',
                formula1=f"Opciones!$D$2:$D${n_tc}",
                allow_blank=True,
            )
            dv_tc.add('I2:I1000')
            ws.add_data_validation(dv_tc)

        column_widths = [22, 18, 18, 28, 28, 14, 24, 22, 18]
        filename = 'plantilla_importar_ong.xlsx'
    else:
        headers = [
            'Nombre completo', 'Tipo identificación', 'Número identificación', 'Cuenta bancaria',
            'Dirección', 'Teléfono', 'Correo o carta o papel', 'Compañía anterior',
            'Compañía actual', 'Producto', 'CUPS LUZ', 'CUPS GAS', 'NIF', 'Tipo cliente',
        ]
        ws.append(headers)
        for col, _ in enumerate(headers, start=1):
            cell = ws.cell(row=1, column=col)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
            cell.border = thin_border

        q_producto = _q_campo_producto()
        campos_producto_ej = CampoForm.objects.filter(
            fecha_elimina__isnull=True, tipo='select'
        ).filter(q_producto).prefetch_related('opciones')
        primer_producto = ''
        for cp in campos_producto_ej:
            op = cp.opciones.filter(activo=True, estado='1').order_by('orden', 'id').first()
            if op:
                primer_producto = (op.value or op.label or '').strip()
                break

        ws.append([
            'Juan Pérez', 'DNI', '12345678A', 'ES12 3456 7890 1234 5678 90',
            'Calle Ejemplo 123', '600123456', 'ejemplo@correo.com',
            'Empresa anterior S.L.', 'Nombre compañía actual',
            primer_producto or '', 'ES0021000000000000AA', '', '12345678Z', '',
        ])

        ws_opciones = wb.create_sheet('Opciones', 1)
        ws_opciones['A1'] = 'Tipo identificación'
        for i, (val, _) in enumerate(TIPO_IDENTIFICACION, start=2):
            ws_opciones.cell(row=i, column=1, value=val)
        ws_opciones['B1'] = 'Compañías actuales'
        servicios = ServicioModel.objects.filter(estado='1', fecha_elimina__isnull=True).order_by('nombre')
        for i, s in enumerate(servicios, start=2):
            ws_opciones.cell(row=i, column=2, value=s.nombre or '')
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

        ws_opciones['F1'] = 'Tipo cliente'
        row_tc = 2
        for v in tipo_cliente_opciones:
            ws_opciones.cell(row=row_tc, column=6, value=v)
            row_tc += 1

        ws_opciones['H1'] = 'NIF'
        ws_opciones['H2'] = 'Número de Identificación Fiscal (campo opcional de Datos base)'

        tipo_opts = ','.join(v[0] for v in TIPO_IDENTIFICACION)
        dv_tipo = DataValidation(type='list', formula1=f'"{tipo_opts}"', allow_blank=True)
        dv_tipo.add('B2:B1000')
        ws.add_data_validation(dv_tipo)

        if servicios.exists():
            n_serv = servicios.count() + 1
            dv_comp = DataValidation(
                type='list', formula1=f"Opciones!$B$2:$B${n_serv}", allow_blank=True,
            )
            dv_comp.add('I2:I1000')
            ws.add_data_validation(dv_comp)

        if productos_vistos:
            n_prod = row_prod
            dv_prod = DataValidation(
                type='list', formula1=f"Opciones!$D$2:$D${n_prod}", allow_blank=True,
            )
            dv_prod.add('J2:J1000')
            ws.add_data_validation(dv_prod)

        if tipo_cliente_opciones:
            n_tc = row_tc
            dv_tc = DataValidation(
                type='list', formula1=f"Opciones!$F$2:$F${n_tc}", allow_blank=True,
            )
            dv_tc.add('N2:N1000')
            ws.add_data_validation(dv_tc)

        column_widths = [22, 18, 18, 28, 28, 14, 24, 22, 28, 18, 20, 20, 16, 18]
        filename = 'importarmasivo_cups.xlsx'

    for col, width in enumerate(column_widths, start=1):
        ws.column_dimensions[ws.cell(row=1, column=col).column_letter].width = width

    for row in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(headers)):
        for cell in row:
            cell.border = thin_border

    buffer = io.BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    return buffer.getvalue(), filename
