"""Servicio principal de PQRS."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import HTTPException, UploadFile, status
from loguru import logger
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.core.enums import (
    ROLES_DE_AREA,
    EstadoAnalisisResponsabilidad,
    EstadoPQRS,
    RolUsuario,
    TIPOS_EVIDENCIA_LABELS,
    TIPOS_EVIDENCIA_REQUERIDOS,
    TIPOS_PRODUCTO_MOTIVO_OPCIONALES,
    TipoEvidencia,
    TipoPQRS,
)
from app.core.permissions import Permiso
from app.core.sede_scope import (
    condicion_pqrs_por_sede,
    exigir_cliente_en_alcance,
    exigir_pqrs_en_alcance,
    exigir_vendedor_en_alcance,
    sede_id_alcance,
)
from app.services import permission_service
from app.core.config import settings
from app.models.area import Area
from app.models.cliente import Cliente
from app.models.evidencia import Evidencia
from app.models.inconformidad import Inconformidad
from app.models.pqrs import PQRS
from app.models.pqrs_analisis_responsabilidad import PqrsAnalisisResponsabilidad
from app.models.pqrs_satisfaccion_cliente import PqrsSatisfaccionCliente
from app.models.categoria_producto import CategoriaProducto
from app.models.producto_catalogo import ProductoCatalogo
from app.models.producto_pqrs import ProductoPQRS
from app.models.producto_pqrs_analisis import ProductoPqrsAnalisis
from app.models.seguimiento import Seguimiento
from app.models.usuario import Usuario
from app.schemas.pqrs import (
    AnalisisResponsabilidadUpsert,
    PQRSCreate,
    PQRSUpdate,
    ProductoPQRSCreate,
    ProductoPQRSUpdate,
    SatisfaccionClienteUpsert,
)
from app.services import devolucion_service, email_service, storage_service


_RADICADO_SUFFIX = {
    TipoPQRS.PETICION.value: "P",
    TipoPQRS.QUEJA.value: "Q",
    TipoPQRS.RECLAMO.value: "R",
    TipoPQRS.SUGERENCIA.value: "S",
    TipoPQRS.OTRO.value: "O",
}


def _generar_radicado(pqrs_id: int, tipo: str) -> str:
    return f"RAD-{pqrs_id:06d}{_RADICADO_SUFFIX.get(tipo, 'O')}"


def _estado_area_desde_conteos(
    n_productos: int | None,
    n_analisis: int | None,
    n_procedentes: int | None,
    analisis_legacy: PqrsAnalisisResponsabilidad | None,
) -> EstadoAnalisisResponsabilidad:
    """Consolida en un solo estado los conceptos emitidos por producto.

    El radicado solo se considera resuelto cuando todos sus productos tienen
    concepto; si falta alguno sigue figurando como no gestionado. Las PQRS
    conceptuadas antes del análisis por producto se resuelven con su análisis
    histórico de radicado.

    Esta es la única regla de consolidación: la usan tanto el listado (que la
    alimenta con agregados SQL) como el detalle (que la alimenta con los
    objetos ya cargados).
    """
    n_productos = int(n_productos or 0)
    n_analisis = int(n_analisis or 0)
    n_procedentes = int(n_procedentes or 0)

    if n_productos and n_analisis == n_productos:
        if n_procedentes == n_productos:
            return EstadoAnalisisResponsabilidad.PROCEDENTE
        if n_procedentes == 0:
            return EstadoAnalisisResponsabilidad.NO_PROCEDENTE
        return EstadoAnalisisResponsabilidad.PARCIALMENTE_PROCEDENTE
    if n_analisis == 0 and analisis_legacy is not None:
        return (
            EstadoAnalisisResponsabilidad.PROCEDENTE
            if analisis_legacy.procedente
            else EstadoAnalisisResponsabilidad.NO_PROCEDENTE
        )
    return EstadoAnalisisResponsabilidad.NO_GESTIONADO


def _estado_area_responsabilidad(pqrs: PQRS) -> EstadoAnalisisResponsabilidad:
    analisis = [p.analisis for p in pqrs.productos if p.analisis is not None]
    return _estado_area_desde_conteos(
        len(pqrs.productos),
        len(analisis),
        sum(1 for a in analisis if a.procedente),
        pqrs.analisis_responsabilidad,
    )


def _resumen_analisis_subquery():
    """Conteo por radicado de productos, conceptos emitidos y procedentes."""
    return (
        select(
            ProductoPQRS.pqrs_id.label("pqrs_id"),
            func.count(ProductoPQRS.id).label("n_productos"),
            func.count(ProductoPqrsAnalisis.id).label("n_analisis"),
            func.coalesce(
                func.sum(
                    case((ProductoPqrsAnalisis.procedente.is_(True), 1), else_=0)
                ),
                0,
            ).label("n_procedentes"),
        )
        .select_from(ProductoPQRS)
        .outerjoin(
            ProductoPqrsAnalisis,
            ProductoPqrsAnalisis.producto_pqrs_id == ProductoPQRS.id,
        )
        .group_by(ProductoPQRS.pqrs_id)
        .subquery()
    )


def _condicion_estado_area_responsable(
    resumen, estado: EstadoAnalisisResponsabilidad
):
    """Traduce a SQL la misma regla de `_estado_area_desde_conteos`."""
    # Sin fila en el resumen (PQRS sin productos) los conteos llegan en NULL.
    completo = and_(
        resumen.c.n_productos > 0,
        resumen.c.n_analisis == resumen.c.n_productos,
    )
    sin_conceptos = or_(resumen.c.n_analisis.is_(None), resumen.c.n_analisis == 0)

    if estado == EstadoAnalisisResponsabilidad.PROCEDENTE:
        return or_(
            and_(completo, resumen.c.n_procedentes == resumen.c.n_productos),
            and_(sin_conceptos, PqrsAnalisisResponsabilidad.procedente.is_(True)),
        )
    if estado == EstadoAnalisisResponsabilidad.NO_PROCEDENTE:
        return or_(
            and_(completo, resumen.c.n_procedentes == 0),
            and_(sin_conceptos, PqrsAnalisisResponsabilidad.procedente.is_(False)),
        )
    if estado == EstadoAnalisisResponsabilidad.PARCIALMENTE_PROCEDENTE:
        return and_(
            completo,
            resumen.c.n_procedentes > 0,
            resumen.c.n_procedentes < resumen.c.n_productos,
        )
    return or_(
        and_(sin_conceptos, PqrsAnalisisResponsabilidad.id.is_(None)),
        and_(
            resumen.c.n_analisis > 0,
            resumen.c.n_analisis < resumen.c.n_productos,
        ),
    )


def _producto_pqrs_desde_create(db: Session, p: ProductoPQRSCreate) -> ProductoPQRS:
    if p.producto_catalogo_id is not None:
        pc = db.get(ProductoCatalogo, p.producto_catalogo_id)
        if not pc or not pc.activo:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Producto de cat?logo no v?lido o inactivo.",
            )
        return ProductoPQRS(
            nombre_producto=pc.nombre,
            cantidad=p.cantidad,
            producto_catalogo_id=pc.id,
            numero_factura=(p.numero_factura or "").strip() or None,
            lote=(p.lote or "").strip() or None,
            comentario=(p.comentario or "").strip() or None,
        )
    return ProductoPQRS(
        nombre_producto=p.nombre_producto.strip(),
        cantidad=p.cantidad,
        producto_catalogo_id=None,
        numero_factura=(p.numero_factura or "").strip() or None,
        lote=(p.lote or "").strip() or None,
        comentario=(p.comentario or "").strip() or None,
    )


def _get_pqrs_or_404(db: Session, pqrs_id: int, actor: Usuario | None = None) -> PQRS:
    pqrs = db.execute(
        select(PQRS)
        .where(PQRS.id == pqrs_id)
        .options(
            selectinload(PQRS.cliente),
            selectinload(PQRS.inconformidad).selectinload(Inconformidad.area),
            selectinload(PQRS.vendedor),
            selectinload(PQRS.productos)
            .selectinload(ProductoPQRS.evidencias),
            selectinload(PQRS.productos)
            .selectinload(ProductoPQRS.producto_catalogo)
            .selectinload(ProductoCatalogo.categoria),
            selectinload(PQRS.productos)
            .selectinload(ProductoPQRS.inconformidad)
            .selectinload(Inconformidad.area),
            selectinload(PQRS.productos)
            .selectinload(ProductoPQRS.analisis)
            .selectinload(ProductoPqrsAnalisis.usuario),
            selectinload(PQRS.evidencias),
            selectinload(PQRS.seguimientos).selectinload(Seguimiento.usuario),
            selectinload(PQRS.analisis_responsabilidad).selectinload(
                PqrsAnalisisResponsabilidad.usuario
            ),
            selectinload(PQRS.satisfaccion_cliente).selectinload(
                PqrsSatisfaccionCliente.usuario
            ),
        )
    ).scalar_one_or_none()
    if not pqrs:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "PQRS no encontrada")
    exigir_pqrs_en_alcance(actor, pqrs)
    return pqrs


def _producto_email_label(producto: ProductoPQRS) -> str:
    cantidad = str(producto.cantidad).rstrip("0").rstrip(".")
    extras = []
    if producto.numero_factura:
        extras.append(f"Factura: {producto.numero_factura}")
    if producto.lote:
        extras.append(f"Lote: {producto.lote}")
    if producto.comentario:
        extras.append(f"Comentario: {producto.comentario}")
    detalle = f" ({' | '.join(extras)})" if extras else ""
    return f"{producto.nombre_producto} - Cantidad: {cantidad or producto.cantidad}{detalle}"


def _evidencia_email_data(evidencia: Evidencia) -> dict[str, str | None]:
    return {
        "nombre": evidencia.nombre_original,
        "url": evidencia.archivo_url,
        "content_type": evidencia.content_type,
    }


def _notify_area_for_pqrs(db: Session, pqrs: PQRS) -> None:
    _ = db
    inc = pqrs.inconformidad
    if not inc or not inc.area:
        return

    area_emails = settings.emails_for_area(inc.area.codigo)
    if not area_emails:
        # Evita ?silencios?: deja pista clara en logs
        from loguru import logger

        logger.warning(
            f"No hay correos configurados para el ?rea '{inc.area.codigo}'. "
            f"Revisa CALIDAD_EMAILS / LOGISTICA_EMAILS / COMERCIAL_EMAILS en .env."
        )
        return

    cliente_nombre = ""
    if pqrs.cliente:
        cliente_nombre = f"{pqrs.cliente.nombre} {pqrs.cliente.apellidos or ''}".strip()

    email_service.notify_quality_complaint_created(
        to_emails=area_emails,
        area_nombre=inc.area.nombre,
        radicado=pqrs.radicado or _generar_radicado(pqrs.id, pqrs.tipo),
        tipo=pqrs.tipo,
        cliente=cliente_nombre,
        factura=pqrs.numero_factura or (pqrs.productos[0].numero_factura if pqrs.productos else None),
        lote=pqrs.lote or (pqrs.productos[0].lote if pqrs.productos else None),
        inconformidad=inc.nombre,
        productos=[_producto_email_label(producto) for producto in pqrs.productos],
        evidencias=[_evidencia_email_data(evidencia) for evidencia in pqrs.evidencias],
        descripcion=pqrs.descripcion,
        fecha_creacion=pqrs.fecha_creacion,
    )


def notify_calidad_for_pqrs(db: Session, pqrs_id: int, actor: Usuario | None = None) -> bool:
    """Notifica al área responsable. En boceto no se envía: se hará al abrirla."""
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    _validar_evidencias_productos_completas(pqrs)
    if pqrs.estado == EstadoPQRS.BOCETO.value:
        return False
    _notify_area_for_pqrs(db, pqrs)
    return True


def _ya_fue_recogida(db: Session, pqrs: PQRS) -> bool:
    if pqrs.estado == EstadoPQRS.RECOGIDA.value:
        return True
    return (
        db.execute(
            select(Seguimiento.id)
            .where(
                Seguimiento.pqrs_id == pqrs.id,
                Seguimiento.estado == EstadoPQRS.RECOGIDA.value,
            )
            .limit(1)
        ).first()
        is not None
    )


def _validar_transicion_estado(
    db: Session, actor: Usuario, pqrs: PQRS, new_state: str
) -> bool:
    """Reglas de cambio de estado. Devuelve True si se abre un boceto (notificar)."""
    recogida = EstadoPQRS.RECOGIDA.value
    if pqrs.es_terminal:
        # Cerrada: el único cambio permitido es marcarla como recogida, una sola vez.
        if (
            pqrs.estado == EstadoPQRS.CERRADA.value
            and new_state == recogida
            and not _ya_fue_recogida(db, pqrs)
        ):
            return False
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS está rechazada; no admite cambios."
            if pqrs.estado == EstadoPQRS.RECHAZADA.value
            else "La PQRS está cerrada; solo puede marcarse como recogida (una única vez).",
        )
    if new_state == recogida and pqrs.estado != recogida and _ya_fue_recogida(db, pqrs):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS ya fue marcada como recogida; este estado solo se asigna una vez.",
        )
    return _validar_transicion_boceto(db, actor, pqrs, new_state)


def _validar_transicion_boceto(
    db: Session, actor: Usuario, pqrs: PQRS, new_state: str
) -> bool:
    """Valida cambios de estado que involucran BOCETO.

    Devuelve True si la PQRS pasa de boceto a abierta (hay que notificar al área).
    """
    if new_state == pqrs.estado:
        return False
    if new_state == EstadoPQRS.BOCETO.value:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Una PQRS no puede regresar al estado boceto.",
        )
    if pqrs.estado != EstadoPQRS.BOCETO.value:
        return False
    permission_service.exigir_permiso(db, actor, Permiso.PQRS_APROBAR_BOCETO)
    if new_state not in (EstadoPQRS.ABIERTA.value, EstadoPQRS.RECHAZADA.value):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Una PQRS en boceto solo puede pasar a abierta o rechazada.",
        )
    if new_state == EstadoPQRS.ABIERTA.value:
        _validar_evidencias_productos_completas(pqrs)
        return True
    return False


def _assert_cliente_usable_por_vendedor(db: Session, cliente: Cliente, vendedor: Usuario) -> None:
    if vendedor.rol != RolUsuario.VENDEDOR.value:
        exigir_cliente_en_alcance(vendedor, cliente)
        return
    if not cliente.activo:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Este cliente est? deshabilitado y no puede usarse en nuevas PQRS.",
        )
    ok = False
    if cliente.vendedor_asignado_id == vendedor.id:
        ok = True
    elif any(u.id == vendedor.id for u in cliente.vendedores_compartidos):
        ok = True
    else:
        row = db.execute(
            select(PQRS.id)
            .where(PQRS.cliente_id == cliente.id, PQRS.vendedor_id == vendedor.id)
            .limit(1)
        ).first()
        if row is not None:
            ok = True
    if not ok:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "No puedes crear PQRS para este cliente.",
        )


def create_pqrs(db: Session, data: PQRSCreate, creador: Usuario) -> PQRS:
    pqrs = _nueva_pqrs(db, data, creador)
    db.commit()
    return _get_pqrs_or_404(db, pqrs.id, creador)


@dataclass
class FotoCreacion:
    """Foto obligatoria enviada junto con la creación de la PQRS."""

    producto_index: int
    tipo: TipoEvidencia
    file: UploadFile
    content: bytes


def validar_fotos_creacion(data: PQRSCreate, fotos: list[FotoCreacion]) -> None:
    """Valida, antes de crear nada, que cada producto tenga sus fotos obligatorias."""
    vistos: set[tuple[int, str]] = set()
    for f in fotos:
        if f.producto_index < 0 or f.producto_index >= len(data.productos):
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Hay fotos asociadas a un producto que no existe.",
            )
        if f.tipo not in TIPOS_EVIDENCIA_REQUERIDOS:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Tipo de evidencia no válido.")
        clave = (f.producto_index, f.tipo.value)
        if clave in vistos:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Se envió más de una foto del mismo tipo para un producto.",
            )
        vistos.add(clave)
        _validar_foto_imagen(f.file.content_type, f.file.filename, estricto=True)

    faltantes: list[str] = []
    for idx, prod in enumerate(data.productos):
        nombre = (prod.nombre_producto or "").strip() or f"Producto {idx + 1}"
        for tipo_ev in TIPOS_EVIDENCIA_REQUERIDOS:
            if (idx, tipo_ev.value) not in vistos:
                faltantes.append(f"{nombre}: falta '{TIPOS_EVIDENCIA_LABELS[tipo_ev]}'")
    if faltantes:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Cada producto requiere las 2 fotos obligatorias. " + "; ".join(faltantes),
        )


def create_pqrs_con_evidencias(
    db: Session,
    data: PQRSCreate,
    fotos: list[FotoCreacion],
    creador: Usuario,
) -> PQRS:
    """Crea la PQRS y sus fotos obligatorias como una sola operación.

    Si alguna foto no se puede almacenar, se eliminan las que ya se guardaron
    y no se crea la PQRS.
    """
    validar_fotos_creacion(data, fotos)

    almacenadas: list[str] = []
    try:
        pqrs = _nueva_pqrs(db, data, creador)
        for f in fotos:
            prod = pqrs.productos[f.producto_index]
            stored = storage_service.store_content(
                f.content, f.file, folder=f"pqrs/{pqrs.id}/productos/{prod.id}"
            )
            almacenadas.append(stored.url)
            db.add(
                Evidencia(
                    pqrs_id=pqrs.id,
                    producto_pqrs_id=prod.id,
                    tipo=f.tipo.value,
                    titulo=TIPOS_EVIDENCIA_LABELS[f.tipo],
                    archivo_url=stored.url,
                    nombre_original=stored.original_name,
                    content_type=stored.content_type,
                )
            )
        db.commit()
    except Exception as e:
        db.rollback()
        for url in almacenadas:
            storage_service.delete_stored(url)
        if isinstance(e, HTTPException):
            raise
        logger.exception("Error guardando las fotos de la PQRS; se revirtió la creación.")
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "No se pudieron guardar las fotos; la PQRS no fue creada. Intenta de nuevo.",
        ) from e
    return _get_pqrs_or_404(db, pqrs.id, creador)


def _nueva_pqrs(db: Session, data: PQRSCreate, creador: Usuario) -> PQRS:
    """Agrega la PQRS a la sesión (flush, sin commit) y le asigna radicado."""
    cliente = db.get(Cliente, data.cliente_id)
    if not cliente:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Cliente no existe.")
    _assert_cliente_usable_por_vendedor(db, cliente, creador)

    vendedor_id = data.vendedor_id or (creador.id if creador.rol == "VENDEDOR" else None)
    if vendedor_id is not None:
        vend = db.get(Usuario, vendedor_id)
        if not vend:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "El vendedor no existe.")
        exigir_vendedor_en_alcance(creador, vend)

    # Toda PQRS (cualquier tipo y creador) nace en boceto hasta que un
    # usuario con permiso de aprobar boceto la abra.
    estado_inicial = EstadoPQRS.BOCETO.value
    primer_producto = data.productos[0] if data.productos else None
    pqrs = PQRS(
        cliente_id=data.cliente_id,
        vendedor_id=vendedor_id,
        tipo=data.tipo.value,
        inconformidad_id=data.inconformidad_id,
        numero_factura=data.numero_factura or (primer_producto.numero_factura if primer_producto else None),
        lote=data.lote or (primer_producto.lote if primer_producto else None),
        descripcion=data.descripcion,
        estado=estado_inicial,
    )
    for prod in data.productos:
        pqrs.productos.append(_producto_pqrs_desde_create(db, prod))

    pqrs.seguimientos.append(
        Seguimiento(
            estado=estado_inicial,
            descripcion=(
                "PQRS creada como boceto."
                if estado_inicial == EstadoPQRS.BOCETO.value
                else "PQRS creada."
            ),
            usuario_id=creador.id,
        )
    )
    db.add(pqrs)
    db.flush()
    pqrs.radicado = _generar_radicado(pqrs.id, pqrs.tipo)
    return pqrs


def _puede_editar_pqrs(db: Session, actor: Usuario | None) -> bool:
    if actor is None:
        return False
    return permission_service.usuario_tiene(db, actor, Permiso.PQRS_EDITAR)


def _puede_subir_evidencia(
    db: Session,
    actor: Usuario | None,
    pqrs: PQRS,
    *,
    carga_inicial: bool = False,
) -> bool:
    if actor is None:
        return False
    if permission_service.usuario_tiene(
        db, actor, Permiso.PQRS_EVIDENCIA_SUBIR, Permiso.PQRS_EDITAR
    ):
        return True
    if actor.rol == RolUsuario.VENDEDOR.value:
        return (
            carga_inicial
            and pqrs.vendedor_id == actor.id
            and pqrs.estado in (EstadoPQRS.BOCETO.value, EstadoPQRS.ABIERTA.value)
        )
    return False


def _validar_foto_imagen(
    content_type: str | None,
    nombre_original: str | None,
    *,
    estricto: bool = False,
) -> None:
    """Valida que sea imagen. En modo estricto exige además extensión de imagen."""
    ct = (content_type or "").lower()
    ext = Path(nombre_original or "").suffix.lower()
    es_ext_imagen = ext in storage_service.IMAGE_EXTENSIONS
    if estricto:
        if es_ext_imagen:
            return
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"La foto '{nombre_original or ''}' debe ser una imagen "
            "JPG, JPEG, PNG, GIF o WEBP.",
        )
    if ct.startswith("image/") or es_ext_imagen:
        return
    raise HTTPException(
        status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
        "Las evidencias de producto deben ser archivos de imagen.",
    )


def _validar_evidencias_productos_completas(pqrs: PQRS) -> None:
    tipo = pqrs.tipo if isinstance(pqrs.tipo, TipoPQRS) else TipoPQRS(pqrs.tipo)
    if not pqrs.productos:
        if tipo in TIPOS_PRODUCTO_MOTIVO_OPCIONALES:
            return
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS debe tener al menos un producto.",
        )
    faltantes: list[str] = []
    for prod in pqrs.productos:
        tipos = {
            e.tipo
            for e in prod.evidencias
            if e.tipo in {t.value for t in TIPOS_EVIDENCIA_REQUERIDOS}
        }
        for tipo_ev in TIPOS_EVIDENCIA_REQUERIDOS:
            if tipo_ev.value not in tipos:
                faltantes.append(
                    f"{prod.nombre_producto}: falta '{TIPOS_EVIDENCIA_LABELS[tipo_ev]}'"
                )
    if faltantes:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Cada producto requiere las 2 fotos obligatorias. "
            + "; ".join(faltantes),
        )


def area_responsable_producto(pqrs: PQRS, producto: ProductoPQRS) -> Area | None:
    """Área que conceptúa el producto: la de su motivo, o la del motivo de la PQRS."""
    if producto.inconformidad and producto.inconformidad.area:
        return producto.inconformidad.area
    if pqrs.inconformidad and pqrs.inconformidad.area:
        return pqrs.inconformidad.area
    return None


_ROLES_GESTION_COMERCIAL = (
    RolUsuario.ADMINISTRATIVO_COMERCIAL.value,
    RolUsuario.ADMINISTRADOR_SEDE.value,
)


def _exigir_area_responsable_producto(
    actor: Usuario, pqrs: PQRS, producto: ProductoPQRS
) -> None:
    area = area_responsable_producto(pqrs, producto)
    if not area:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "El producto no tiene un motivo con área responsable asignada.",
        )
    if actor.rol == RolUsuario.ADMINISTRADOR.value:
        return
    # Administrativo comercial y administrador de sede: todas las áreas excepto CALIDAD.
    gestor_comercial = (
        actor.rol in _ROLES_GESTION_COMERCIAL
        and area.codigo != RolUsuario.CALIDAD.value
    )
    if actor.rol != area.codigo and not gestor_comercial:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            f"Solo usuarios del área {area.codigo} pueden conceptuar este producto.",
        )


def upsert_analisis_producto(
    db: Session,
    pqrs_id: int,
    producto_id: int,
    data: AnalisisResponsabilidadUpsert,
    actor: Usuario,
) -> ProductoPqrsAnalisis:
    """Registra o actualiza el concepto de procedencia de un producto."""
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if pqrs.estado == EstadoPQRS.RECHAZADA.value:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS está rechazada; no se puede modificar el análisis.",
        )
    # En PQRS cerrada, solo administradores, administrativo comercial y los roles
    # de área (CALIDAD, LOGISTICA) pueden seguir gestionando el análisis
    # (cada uno dentro de sus áreas).
    if pqrs.esta_cerrada and actor.rol not in (
        RolUsuario.ADMINISTRADOR.value,
        *ROLES_DE_AREA,
        *_ROLES_GESTION_COMERCIAL,
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "La PQRS está cerrada; no tienes permisos para modificar el análisis.",
        )

    producto = next((p for p in pqrs.productos if p.id == producto_id), None)
    if producto is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND, "El producto no pertenece a esta PQRS."
        )
    _exigir_area_responsable_producto(actor, pqrs, producto)

    comentario = data.comentario.strip()
    if not comentario:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "El comentario del análisis es obligatorio.",
        )

    analisis = producto.analisis
    if analisis is None:
        analisis = ProductoPqrsAnalisis(
            producto_pqrs_id=producto.id,
            procedente=data.procedente,
            comentario=comentario,
            usuario_id=actor.id,
        )
        db.add(analisis)
    else:
        analisis.procedente = data.procedente
        analisis.comentario = comentario
        analisis.usuario_id = actor.id
        analisis.fecha_actualizacion = datetime.now(tz=timezone.utc)

    db.commit()
    db.refresh(analisis)
    return analisis


def upsert_satisfaccion_cliente(
    db: Session,
    pqrs_id: int,
    data: SatisfaccionClienteUpsert,
    actor: Usuario,
) -> PqrsSatisfaccionCliente:
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if actor.rol not in (RolUsuario.ADMINISTRADOR.value, *_ROLES_GESTION_COMERCIAL):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "No tienes permisos para registrar la satisfacción del cliente.",
        )

    registro = pqrs.satisfaccion_cliente
    if registro is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La satisfacción del cliente ya fue registrada y no se puede modificar.",
        )

    comentarios = (data.comentarios or "").strip() or None
    registro = PqrsSatisfaccionCliente(
        pqrs_id=pqrs.id,
        atencion_oportunidad=(
            data.atencion_oportunidad.value if data.atencion_oportunidad else None
        ),
        expectativa_cumplida=data.expectativa_cumplida,
        comentarios=comentarios,
        usuario_id=actor.id,
    )
    db.add(registro)

    db.commit()
    db.refresh(registro)
    return registro


def list_pqrs(
    db: Session,
    *,
    estado: EstadoPQRS | None = None,
    tipo: TipoPQRS | None = None,
    cliente_id: int | None = None,
    vendedor_id: int | None = None,
    ciudad: str | None = None,
    estado_area_responsable: EstadoAnalisisResponsabilidad | None = None,
    inconformidad_id: int | None = None,
    producto_catalogo_id: int | None = None,
    categoria_id: int | None = None,
    fecha_desde: datetime | None = None,
    fecha_hasta: datetime | None = None,
    q: str | None = None,
    page: int = 1,
    size: int = 20,
    actor: Usuario | None = None,
) -> tuple[list[dict[str, Any]], int]:
    if actor is not None and actor.rol == RolUsuario.VENDEDOR.value:
        if not _puede_editar_pqrs(db, actor):
            vendedor_id = actor.id

    sede_cond = condicion_pqrs_por_sede(actor)

    resumen = _resumen_analisis_subquery()

    stmt = (
        select(
            PQRS,
            Cliente.nombre,
            Cliente.apellidos,
            Usuario.nombre.label("vendedor_nombre"),
            resumen.c.n_productos,
            resumen.c.n_analisis,
            resumen.c.n_procedentes,
        )
        .join(Cliente, Cliente.id == PQRS.cliente_id)
        .outerjoin(Usuario, Usuario.id == PQRS.vendedor_id)
        .outerjoin(Inconformidad, Inconformidad.id == PQRS.inconformidad_id)
        .outerjoin(
            PqrsAnalisisResponsabilidad,
            PqrsAnalisisResponsabilidad.pqrs_id == PQRS.id,
        )
        .outerjoin(resumen, resumen.c.pqrs_id == PQRS.id)
        .options(
            selectinload(PQRS.inconformidad).selectinload(Inconformidad.area),
            selectinload(PQRS.analisis_responsabilidad),
        )
    )
    conditions = []
    if estado:
        conditions.append(PQRS.estado == estado.value)
    if tipo:
        conditions.append(PQRS.tipo == tipo.value)
    if cliente_id:
        conditions.append(PQRS.cliente_id == cliente_id)
    if vendedor_id:
        conditions.append(PQRS.vendedor_id == vendedor_id)
    if ciudad and ciudad.strip():
        conditions.append(func.lower(func.trim(Cliente.ciudad)) == ciudad.strip().lower())
    if estado_area_responsable:
        conditions.append(
            _condicion_estado_area_responsable(resumen, estado_area_responsable)
        )
    if inconformidad_id:
        conditions.append(PQRS.inconformidad_id == inconformidad_id)
    if producto_catalogo_id:
        conditions.append(
            PQRS.id.in_(
                select(ProductoPQRS.pqrs_id).where(
                    ProductoPQRS.producto_catalogo_id == producto_catalogo_id
                )
            )
        )
    elif categoria_id:
        conditions.append(
            PQRS.id.in_(
                select(ProductoPQRS.pqrs_id)
                .join(
                    ProductoCatalogo,
                    ProductoCatalogo.id == ProductoPQRS.producto_catalogo_id,
                )
                .where(ProductoCatalogo.categoria_id == categoria_id)
            )
        )
    if fecha_desde:
        conditions.append(PQRS.fecha_creacion >= fecha_desde)
    if fecha_hasta:
        conditions.append(PQRS.fecha_creacion <= fecha_hasta)
    if q:
        like = f"%{q.strip().lower()}%"
        conditions.append(
            or_(
                func.lower(PQRS.radicado).like(like),
                func.lower(PQRS.numero_factura).like(like),
                func.lower(PQRS.descripcion).like(like),
                func.lower(Cliente.nombre).like(like),
                func.lower(Cliente.nit).like(like),
            )
        )
    if sede_cond is not None:
        conditions.append(sede_cond)
    if conditions:
        stmt = stmt.where(and_(*conditions))

    count_stmt = select(func.count(PQRS.id)).select_from(PQRS)
    if conditions:
        count_stmt = (
            count_stmt
            .join(Cliente, Cliente.id == PQRS.cliente_id)
            .outerjoin(Usuario, Usuario.id == PQRS.vendedor_id)
            .outerjoin(Inconformidad, Inconformidad.id == PQRS.inconformidad_id)
            .outerjoin(
                PqrsAnalisisResponsabilidad,
                PqrsAnalisisResponsabilidad.pqrs_id == PQRS.id,
            )
            .outerjoin(resumen, resumen.c.pqrs_id == PQRS.id)
            .where(and_(*conditions))
        )
    total = int(db.execute(count_stmt).scalar_one())

    rows = db.execute(
        stmt.order_by(PQRS.fecha_creacion.desc())
        .offset((page - 1) * size)
        .limit(size)
    ).all()

    items: list[dict[str, Any]] = []
    for row in rows:
        pqrs: PQRS = row[0]
        cliente_nombre = f"{row[1] or ''} {row[2] or ''}".strip()
        inc_responsable = pqrs.inconformidad
        items.append(
            {
                "id": pqrs.id,
                "radicado": pqrs.radicado or _generar_radicado(pqrs.id, pqrs.tipo),
                "tipo": pqrs.tipo,
                "estado": pqrs.estado,
                "cliente_id": pqrs.cliente_id,
                "cliente_nombre": cliente_nombre,
                "vendedor_id": pqrs.vendedor_id,
                "vendedor_nombre": row[3],
                "area_codigo": inc_responsable.area.codigo if inc_responsable else None,
                "area_nombre": inc_responsable.area.nombre if inc_responsable else None,
                "inconformidad_id": inc_responsable.id if inc_responsable else None,
                "inconformidad_nombre": inc_responsable.nombre if inc_responsable else None,
                "estado_area_responsable": _estado_area_desde_conteos(
                    row[4], row[5], row[6], pqrs.analisis_responsabilidad
                ).value,
                "numero_factura": pqrs.numero_factura,
                "fecha_creacion": pqrs.fecha_creacion,
                "fecha_cierre": pqrs.fecha_cierre,
            }
        )
    return items, total


def opciones_filtro_listado(
    db: Session, actor: Usuario | None = None
) -> dict[str, Any]:
    ciudades_stmt = (
        select(func.min(Cliente.ciudad))
        .join(PQRS, PQRS.cliente_id == Cliente.id)
        .where(
            Cliente.ciudad.is_not(None),
            func.trim(Cliente.ciudad) != "",
        )
        .group_by(func.lower(func.trim(Cliente.ciudad)))
        .order_by(func.min(Cliente.ciudad))
    )
    if (
        actor is not None
        and actor.rol == RolUsuario.VENDEDOR.value
        and not _puede_editar_pqrs(db, actor)
    ):
        ciudades_stmt = ciudades_stmt.where(PQRS.vendedor_id == actor.id)
    sede_cond = condicion_pqrs_por_sede(actor)
    if sede_cond is not None:
        ciudades_stmt = ciudades_stmt.outerjoin(Usuario, Usuario.id == PQRS.vendedor_id).where(
            sede_cond
        )

    ciudades = [
        c.strip()
        for c in db.execute(ciudades_stmt).scalars().all()
        if c and c.strip()
    ]
    areas = list(db.execute(select(Area).order_by(Area.nombre.asc())).scalars())
    categorias = list(
        db.execute(
            select(CategoriaProducto)
            .where(CategoriaProducto.activo.is_(True))
            .order_by(CategoriaProducto.nombre.asc())
        ).scalars()
    )
    productos = list(
        db.execute(
            select(ProductoCatalogo)
            .options(selectinload(ProductoCatalogo.categoria))
            .where(ProductoCatalogo.activo.is_(True))
            .order_by(ProductoCatalogo.nombre.asc())
        ).scalars()
    )
    inconformidades = list(
        db.execute(
            select(Inconformidad)
            .options(selectinload(Inconformidad.area))
            .join(Inconformidad.area)
            .where(Inconformidad.activo.is_(True))
            .order_by(Area.nombre.asc(), Inconformidad.nombre.asc())
        ).scalars()
    )
    return {
        "ciudades": ciudades,
        "areas": [{"id": a.id, "codigo": a.codigo, "nombre": a.nombre} for a in areas],
        "inconformidades": [
            {
                "id": i.id,
                "nombre": i.nombre,
                "area_id": i.area_id,
                "area_nombre": i.area.nombre if i.area else None,
            }
            for i in inconformidades
        ],
        "categorias": [{"id": c.id, "nombre": c.nombre} for c in categorias],
        "productos": [
            {
                "id": p.id,
                "nombre": p.nombre,
                "categoria_id": p.categoria_id,
                "categoria_nombre": p.categoria.nombre if p.categoria else None,
            }
            for p in productos
        ],
    }


def get_pqrs_detail(db: Session, pqrs_id: int, actor: Usuario | None = None) -> PQRS:
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if (
        actor is not None
        and actor.rol == RolUsuario.VENDEDOR.value
        and pqrs.vendedor_id != actor.id
        and not _puede_editar_pqrs(db, actor)
    ):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "No tienes permisos para ver esta PQRS.",
        )
    exigir_pqrs_en_alcance(actor, pqrs)
    return pqrs


def update_pqrs(
    db: Session, pqrs_id: int, data: PQRSUpdate, actor: Usuario
) -> PQRS:
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    permission_service.exigir_permiso(db, actor, Permiso.PQRS_EDITAR)
    changes = data.model_dump(exclude_unset=True)

    # En una PQRS cerrada solo se acepta el cambio de estado a recogida;
    # el resto de campos se ignora.
    era_terminal = pqrs.es_terminal
    if era_terminal and changes and changes.get("estado") is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS est? cerrada o rechazada; no admite modificaciones.",
        )

    abre_boceto = False
    if "estado" in changes and changes["estado"] is not None:
        new_state = changes["estado"].value if hasattr(changes["estado"], "value") else changes["estado"]
        abre_boceto = _validar_transicion_estado(db, actor, pqrs, new_state)
        if new_state != pqrs.estado:
            pqrs.estado = new_state
            if new_state in (EstadoPQRS.CERRADA.value, EstadoPQRS.RECHAZADA.value):
                pqrs.fecha_cierre = datetime.now(tz=timezone.utc)
            pqrs.seguimientos.append(
                Seguimiento(
                    estado=new_state,
                    descripcion=data.descripcion or f"Estado actualizado a {new_state}",
                    usuario_id=actor.id,
                )
            )

    if era_terminal:
        changes = {}

    if "vendedor_id" in changes and changes["vendedor_id"] is not None:
        vend = db.get(Usuario, changes["vendedor_id"])
        if not vend:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "El vendedor no existe.")
        exigir_vendedor_en_alcance(actor, vend)

    for key in ("descripcion", "numero_factura", "lote", "inconformidad_id", "vendedor_id"):
        if key in changes and changes[key] is not None:
            setattr(pqrs, key, changes[key])

    db.commit()
    db.refresh(pqrs)

    if abre_boceto:
        _notify_area_for_pqrs(db, pqrs)
    if pqrs.estado == EstadoPQRS.CERRADA.value and pqrs.cliente and pqrs.cliente.correo:
        email_service.notify_pqrs_closed(
            to_email=pqrs.cliente.correo,
            radicado=pqrs.radicado or _generar_radicado(pqrs.id, pqrs.tipo),
            tipo=pqrs.tipo,
            respuesta=data.descripcion or "Se cerr? la solicitud.",
        )
    devolucion_service.ensure_devolucion_pendiente(
        db,
        pqrs,
        usuario_id=actor.id,
    )
    return _get_pqrs_or_404(db, pqrs.id, actor)


def add_productos(
    db: Session, pqrs_id: int, productos: list[ProductoPQRSCreate], actor: Usuario | None = None
) -> list[ProductoPQRS]:
    if actor is not None:
        permission_service.exigir_permiso(db, actor, Permiso.PQRS_EDITAR)
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if pqrs.es_terminal:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS est? cerrada o rechazada; no se pueden agregar productos.",
        )
    creados: list[ProductoPQRS] = []
    for p in productos:
        obj = _producto_pqrs_desde_create(db, p)
        obj.pqrs_id = pqrs.id
        db.add(obj)
        creados.append(obj)
    db.commit()
    for c in creados:
        db.refresh(c)
    return creados


def update_producto(
    db: Session,
    pqrs_id: int,
    producto_id: int,
    data: ProductoPQRSUpdate,
    actor: Usuario,
) -> ProductoPQRS:
    permission_service.exigir_permiso(db, actor, Permiso.PQRS_EDITAR)
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if pqrs.es_terminal:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS está cerrada o rechazada; no se pueden modificar productos.",
        )
    prod = db.execute(
        select(ProductoPQRS)
        .where(ProductoPQRS.id == producto_id, ProductoPQRS.pqrs_id == pqrs_id)
        .options(
            selectinload(ProductoPQRS.evidencias),
            selectinload(ProductoPQRS.producto_catalogo).selectinload(
                ProductoCatalogo.categoria
            ),
        )
    ).scalar_one_or_none()
    if not prod:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Producto no encontrado")

    changes = data.model_dump(exclude_unset=True)
    if "producto_catalogo_id" in changes and changes["producto_catalogo_id"] is not None:
        pc = db.get(ProductoCatalogo, changes["producto_catalogo_id"])
        if not pc or not pc.activo:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Producto de catálogo no válido o inactivo.",
            )
        if prod.producto_catalogo_id != pc.id:
            for ev in list(prod.evidencias):
                db.delete(ev)
            prod.producto_catalogo_id = pc.id
            prod.nombre_producto = pc.nombre
    if "cantidad" in changes and changes["cantidad"] is not None:
        prod.cantidad = changes["cantidad"]
    if "numero_factura" in changes and changes["numero_factura"] is not None:
        prod.numero_factura = changes["numero_factura"].strip() or None
    if "lote" in changes and changes["lote"] is not None:
        prod.lote = changes["lote"].strip() or None
    if "comentario" in changes:
        comentario = changes["comentario"]
        prod.comentario = (comentario.strip() or None) if isinstance(comentario, str) else None

    # Mantener cabecera alineada con el primer producto si se edita ese.
    primer = (
        db.execute(
            select(ProductoPQRS)
            .where(ProductoPQRS.pqrs_id == pqrs_id)
            .order_by(ProductoPQRS.id.asc())
            .limit(1)
        )
        .scalars()
        .first()
    )
    if primer and primer.id == prod.id:
        if prod.numero_factura:
            pqrs.numero_factura = prod.numero_factura
        if prod.lote:
            pqrs.lote = prod.lote

    db.commit()
    prod = db.execute(
        select(ProductoPQRS)
        .where(ProductoPQRS.id == producto_id, ProductoPQRS.pqrs_id == pqrs_id)
        .options(
            selectinload(ProductoPQRS.evidencias),
            selectinload(ProductoPQRS.producto_catalogo).selectinload(
                ProductoCatalogo.categoria
            ),
        )
    ).scalar_one()
    return prod


def delete_producto(
    db: Session, pqrs_id: int, producto_id: int, actor: Usuario | None = None
) -> None:
    if actor is not None:
        permission_service.exigir_permiso(db, actor, Permiso.PQRS_EDITAR)
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if pqrs.es_terminal:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS está cerrada o rechazada; no se pueden eliminar productos.",
        )
    tipo = pqrs.tipo if isinstance(pqrs.tipo, TipoPQRS) else TipoPQRS(pqrs.tipo)
    if tipo not in TIPOS_PRODUCTO_MOTIVO_OPCIONALES and len(pqrs.productos) <= 1:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Esta PQRS requiere al menos un producto; no se puede eliminar el último.",
        )
    prod = db.execute(
        select(ProductoPQRS).where(
            ProductoPQRS.id == producto_id, ProductoPQRS.pqrs_id == pqrs_id
        )
    ).scalar_one_or_none()
    if not prod:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Producto no encontrado")
    db.delete(prod)
    db.commit()


def delete_pqrs(db: Session, pqrs_id: int, actor: Usuario) -> None:
    permission_service.exigir_permiso(db, actor, Permiso.PQRS_ELIMINAR)
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    db.delete(pqrs)
    db.commit()


def add_evidencia(
    db: Session,
    pqrs_id: int,
    archivo_url: str,
    nombre_original: str | None,
    content_type: str | None,
    *,
    producto_pqrs_id: int,
    tipo: TipoEvidencia,
    actor: Usuario | None = None,
    carga_inicial: bool = False,
) -> Evidencia:
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    if not _puede_subir_evidencia(db, actor, pqrs, carga_inicial=carga_inicial):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "No tienes permisos para subir evidencias en esta PQRS.",
        )
    if pqrs.es_terminal:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "La PQRS está cerrada o rechazada; no se pueden subir evidencias.",
        )
    if tipo not in TIPOS_EVIDENCIA_REQUERIDOS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Tipo de evidencia no válido.")

    prod = db.execute(
        select(ProductoPQRS).where(
            ProductoPQRS.id == producto_pqrs_id,
            ProductoPQRS.pqrs_id == pqrs_id,
        )
    ).scalar_one_or_none()
    if not prod:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Producto no encontrado en esta PQRS.")

    _validar_foto_imagen(content_type, nombre_original)

    # Un producto solo puede tener una foto por tipo (uq_evidencia_producto_tipo).
    # Si ya existe, se actualiza en sitio para evitar violación de integridad.
    existing = db.execute(
        select(Evidencia).where(
            Evidencia.producto_pqrs_id == producto_pqrs_id,
            Evidencia.tipo == tipo.value,
        )
    ).scalar_one_or_none()

    if existing:
        existing.archivo_url = archivo_url
        existing.nombre_original = nombre_original
        existing.content_type = content_type
        existing.titulo = TIPOS_EVIDENCIA_LABELS[tipo]
        existing.fecha_subida = datetime.now(tz=timezone.utc)
        db.commit()
        db.refresh(existing)
        return existing

    ev = Evidencia(
        pqrs_id=pqrs_id,
        producto_pqrs_id=producto_pqrs_id,
        tipo=tipo.value,
        titulo=TIPOS_EVIDENCIA_LABELS[tipo],
        archivo_url=archivo_url,
        nombre_original=nombre_original,
        content_type=content_type,
    )
    db.add(ev)
    db.commit()
    db.refresh(ev)
    return ev


def add_seguimiento(
    db: Session, pqrs_id: int, estado: EstadoPQRS, descripcion: str | None, actor: Usuario
) -> Seguimiento:
    permission_service.exigir_permiso(db, actor, Permiso.PQRS_SEGUIMIENTO_CREAR)
    pqrs = _get_pqrs_or_404(db, pqrs_id, actor)
    abre_boceto = _validar_transicion_estado(db, actor, pqrs, estado.value)
    seg = Seguimiento(
        pqrs_id=pqrs.id,
        usuario_id=actor.id,
        estado=estado.value,
        descripcion=descripcion,
    )
    db.add(seg)

    if pqrs.estado != estado.value:
        pqrs.estado = estado.value
        if estado in (EstadoPQRS.CERRADA, EstadoPQRS.RECHAZADA):
            pqrs.fecha_cierre = datetime.now(tz=timezone.utc)

    db.commit()
    db.refresh(seg)
    db.refresh(pqrs)
    if abre_boceto:
        _notify_area_for_pqrs(db, pqrs)
    devolucion_service.ensure_devolucion_pendiente(
        db,
        pqrs,
        usuario_id=actor.id,
        observaciones=descripcion,
    )
    return seg


def listar_seguimientos(
    db: Session, pqrs_id: int, actor: Usuario | None = None
) -> list[Seguimiento]:
    _get_pqrs_or_404(db, pqrs_id, actor)
    return list(
        db.execute(
            select(Seguimiento)
            .where(Seguimiento.pqrs_id == pqrs_id)
            .order_by(Seguimiento.fecha.desc())
            .options(selectinload(Seguimiento.usuario))
        ).scalars()
    )


