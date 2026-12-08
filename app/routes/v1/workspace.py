import os
import re
import uuid
import logging
from typing import List, Dict, Any, Optional
from fastapi import APIRouter, HTTPException, status, Depends, Query
from sqlalchemy.orm import Session
from sqlalchemy import text
from ...clients.geoserver_client import geoserver_client
from ...schemas.v1.spatial_data import WorkspaceCreateRequest, WorkspaceUpdateRequest
from ...config.database import get_db, engine, spatial_engine
from ...security.auth import get_verified_key
from ...security.rate_limiter import rate_limit
from ...models.spatial_data import WorkspaceMetadata, VectorLayer, RasterMetadata, LayerGroupMetadata
from ...models.ingest_job import IngestJob
from ...models.api_key import ApiKeyType
from ...services.hash_id import encode_id, decode_id, resolve_workspace
from .layer import build_dynamic_wms_url

logger = logging.getLogger("geoserver_service.workspace")
router = APIRouter(prefix="/workspaces", tags=["Workspaces"])

def slugify_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]", "_", name.lower().strip())
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        cleaned = "workspace"
    if not cleaned.startswith("ws_"):
        cleaned = f"ws_{cleaned}"
    return f"{cleaned[:35]}_{uuid.uuid4().hex[:6]}"

@router.get(
    "",
    response_model=List[Dict[str, Any]],
    dependencies=[Depends(rate_limit("read"))]
)
def list_workspaces(
    all: bool = Query(False, description="Tampilkan semua workspace jika pemanggil adalah admin/primary"),
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    """
    Mengambil seluruh workspace dari GeoServer yang sesuai dengan API Key pengguna (api_key_id == key.id).
    Primary Key (Admin) hanya melihat semua workspace jika query param all=True.
    """
    raw_workspaces = geoserver_client.get_workspaces()
    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY

    if is_primary and all:
        meta_rows = db.query(WorkspaceMetadata).order_by(WorkspaceMetadata.created_at.desc()).all()
    else:
        meta_rows = db.query(WorkspaceMetadata).filter(
            WorkspaceMetadata.api_key_id == key.id
        ).order_by(WorkspaceMetadata.created_at.desc()).all()

    geoserver_names = {ws.get("name"): ws for ws in raw_workspaces if ws.get("name")}

    results = []
    for meta in meta_rows:
        ws_name = meta.workspace_name
        ws_geo = geoserver_names.get(ws_name)
        hashed_id = encode_id(meta.raw_id) if meta.raw_id is not None else ws_name

        results.append({
            "id": hashed_id,
            "hashed_id": hashed_id,
            "raw_id": meta.raw_id,
            "workspace_name": ws_name,
            "ws_name": ws_name,
            "name": meta.display_name or ws_name,
            "display_name": meta.display_name or ws_name,
            "visibility": meta.visibility or "private",
            "created_at": meta.created_at.isoformat() if meta.created_at else None,
            "href": ws_geo.get("href") if ws_geo else None
        })

    return results

@router.get("/{identifier}")
def get_workspace(
    identifier: str,
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    meta = resolve_workspace(db, identifier)
    ws_name = meta.workspace_name if meta else identifier

    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY
    if meta and not is_primary and meta.api_key_id != key.id:
        raise HTTPException(status_code=403, detail="You do not have access to this workspace.")

    ws = geoserver_client.get_workspace(ws_name)
    if not ws:
        raise HTTPException(status_code=404, detail=f"Workspace '{identifier}' not found in GeoServer.")

    hashed_id = encode_id(meta.raw_id) if meta and meta.raw_id is not None else ws_name
    return {
        **ws,
        "id": hashed_id,
        "hashed_id": hashed_id,
        "raw_id": meta.raw_id if meta else None,
        "name": meta.display_name if meta else ws_name,
        "display_name": meta.display_name if meta else ws_name,
        "workspace_name": ws_name,
        "ws_name": ws_name,
        "visibility": meta.visibility if meta else "private",
        "created_at": meta.created_at.isoformat() if meta and meta.created_at else None,
    }

@router.get(
    "/{identifier}/layers",
    dependencies=[Depends(rate_limit("read"))]
)
def get_workspace_layers(
    identifier: str,
    layer_type: Optional[str] = Query(None, description="Filter tipe layer: 'vector' atau 'raster'"),
    include_geoserver: bool = Query(False, description="Sertakan juga daftar raw layer langsung dari GeoServer REST API"),
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    """
    Mengambil semua data layer di dalam workspace tertentu.
    Mendukung identifier berupa Hashed ID atau nama teknis GeoServer.
    """
    from .layer import _detect_file_format

    meta = resolve_workspace(db, identifier)
    ws_name = meta.workspace_name if meta else identifier

    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY
    if meta and not is_primary and meta.api_key_id != key.id:
        raise HTTPException(status_code=403, detail="You do not have access to this workspace.")

    ws_geo = geoserver_client.get_workspace(ws_name)
    if not ws_geo and not meta:
        raise HTTPException(status_code=404, detail=f"Workspace '{identifier}' not found.")

    result = []
    if layer_type != "raster":
        vec_q = db.query(VectorLayer).filter(VectorLayer.workspace_name == ws_name)
        if not is_primary and meta and meta.api_key_id:
            vec_q = vec_q.filter(VectorLayer.api_key_id == key.id)
        vectors = vec_q.order_by(VectorLayer.created_at.desc()).all()
        for v in vectors:
            v_fmt = v.file_format or _detect_file_format(v.file_path, "shp")
            result.append({
                "id": str(v.id),
                "type": "vector",
                "layer_type": "vector",
                "data_type": v_fmt,
                "file_format": v_fmt,
                "workspace_name": ws_name,
                "table_name": v.table_name,
                "geoserver_name": v.table_name,
                "layer_name": v.layer_name,
                "display_name": v.layer_name,
                "geom_type": v.geom_type,
                "geometry_type": v.geom_type,
                "feature_count": v.feature_count,
                "bbox": v.bbox,
                "srid": v.srid or 4326,
                "epsg": v.srid or 4326,
                "wms_url": build_dynamic_wms_url(ws_name),
                "wms_layers_param": f"{ws_name}:{v.table_name}",
                "symbology": v.symbology,
                "style_name": v.symbology.get("style_name") if isinstance(v.symbology, dict) else None,
                "created_at": str(v.created_at)
            })

    if layer_type != "vector":
        ras_q = db.query(RasterMetadata).filter(RasterMetadata.workspace_name == ws_name)
        if not is_primary and meta and meta.api_key_id:
            ras_q = ras_q.filter(RasterMetadata.api_key_id == key.id)
        rasters = ras_q.order_by(RasterMetadata.created_at.desc()).all()
        for r in rasters:
            r_fmt = _detect_file_format(r.file_path, "tif")
            result.append({
                "id": str(r.id),
                "type": "raster",
                "layer_type": "raster",
                "data_type": r_fmt,
                "file_format": r_fmt,
                "workspace_name": ws_name,
                "store_name": r.store_name,
                "geoserver_name": r.store_name,
                "layer_name": r.layer_name,
                "display_name": r.layer_name,
                "bbox": r.bbox,
                "dimensions": r.dimensions,
                "epsg": r.epsg or 4326,
                "wms_url": build_dynamic_wms_url(ws_name),
                "wms_layers_param": f"{ws_name}:{r.store_name}",
                "symbology": r.symbology,
                "style_name": r.symbology.get("style_name") if isinstance(r.symbology, dict) else None,
                "created_at": str(r.created_at)
            })

    hashed_id = encode_id(meta.raw_id) if meta and meta.raw_id is not None else ws_name
    for item in result:
        item["workspace_id"] = hashed_id
        item["workspace_hashed_id"] = hashed_id
        item["workspace_display_name"] = meta.display_name if meta else ws_name

    result.sort(key=lambda x: str(x.get("created_at") or ""), reverse=True)

    resp = {
        "success": True,
        "workspace": {
            "id": hashed_id,
            "hashed_id": hashed_id,
            "raw_id": meta.raw_id if meta else None,
            "workspace_name": ws_name,
            "ws_name": ws_name,
            "display_name": meta.display_name if meta else ws_name
        },
        "total": len(result),
        "data": result
    }

    if include_geoserver:
        resp["geoserver_layers"] = geoserver_client.get_layers(workspace_name=ws_name)

    return resp

@router.post(
    "",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(rate_limit("upload"))]
)
def create_workspace(
    body: WorkspaceCreateRequest,
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    display = (body.display_name or body.name_workspace or body.workspace_name or "Workspace").strip()

    if body.workspace_name and re.match(r"^[a-zA-Z0-9_\-]+$", body.workspace_name):
        technical_name = body.workspace_name
    else:
        technical_name = slugify_name(display)

    existing_meta = db.query(WorkspaceMetadata).filter(WorkspaceMetadata.workspace_name == technical_name).first()
    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY
    if existing_meta and not is_primary and existing_meta.api_key_id != getattr(key, "id", None):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="A workspace with this technical name belongs to another user."
        )

    # 1. Create in GeoServer
    success = geoserver_client.create_workspace(technical_name)
    if not success:
        raise HTTPException(status_code=500, detail=f"Failed to create workspace '{technical_name}' in GeoServer.")

    # 2. Save or update metadata in spatial database
    meta = existing_meta
    if not meta:
        meta = WorkspaceMetadata(
            id=uuid.uuid4(),
            api_key_id=getattr(key, "id", None),
            workspace_name=technical_name,
            display_name=display,
            visibility=body.visibility or "private"
        )
        db.add(meta)
    else:
        meta.display_name = display
        meta.visibility = body.visibility or "private"

    try:
        db.commit()
        db.refresh(meta)
    except Exception as e:
        db.rollback()
        logger.error(f"Error saving WorkspaceMetadata for '{technical_name}': {e}", exc_info=True)
        # Rollback workspace in GeoServer if database save fails
        geoserver_client.delete_workspace(technical_name, recurse=True)
        raise HTTPException(status_code=500, detail=f"Failed to save workspace metadata: {str(e)}")

    hashed_id = encode_id(meta.raw_id) if meta and meta.raw_id is not None else technical_name

    return {
        "success": True,
        "id": hashed_id,
        "hashed_id": hashed_id,
        "raw_id": meta.raw_id if meta else None,
        "name": display,
        "workspace_name": technical_name,
        "ws_name": technical_name,
        "display_name": display,
        "visibility": meta.visibility,
        "created_at": meta.created_at.isoformat() if meta.created_at else None,
        "detail": f"Workspace '{display}' created successfully."
    }

@router.patch(
    "/{identifier}",
    dependencies=[Depends(rate_limit("upload"))]
)
def update_workspace(
    identifier: str,
    body: WorkspaceUpdateRequest,
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    """
    Memperbarui display_name (dan opsional visibility) workspace di database.
    Nama teknis GeoServer (workspace_name) tidak diubah agar endpoint OGC tetap stabil.
    """
    meta = resolve_workspace(db, identifier)
    if not meta:
        raise HTTPException(status_code=404, detail=f"Workspace '{identifier}' not found.")

    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY
    if not is_primary and meta.api_key_id != getattr(key, "id", None):
        raise HTTPException(status_code=403, detail="You do not have access to update this workspace.")

    new_display = (body.display_name or "").strip()
    if not new_display:
        raise HTTPException(status_code=400, detail="display_name cannot be empty.")

    meta.display_name = new_display
    if body.visibility in ("private", "public"):
        meta.visibility = body.visibility

    db.commit()
    db.refresh(meta)

    hashed_id = encode_id(meta.raw_id) if meta.raw_id is not None else meta.workspace_name
    return {
        "success": True,
        "id": hashed_id,
        "hashed_id": hashed_id,
        "raw_id": meta.raw_id,
        "name": meta.display_name,
        "display_name": meta.display_name,
        "workspace_name": meta.workspace_name,
        "ws_name": meta.workspace_name,
        "visibility": meta.visibility or "private",
        "created_at": meta.created_at.isoformat() if meta.created_at else None,
        "detail": f"Workspace display name updated to '{meta.display_name}'."
    }

@router.delete("/{identifier}")
def delete_workspace(
    identifier: str,
    recurse: bool = True,
    db: Session = Depends(get_db),
    key = Depends(get_verified_key)
):
    """
    Mendukung penghapusan workspace menggunakan Hashed ID atau nama teknis GeoServer.
    Menghapus:
    1. Workspace di GeoServer (beserta seluruh store & layernya via recurse=True).
    2. Seluruh vector layer di PostGIS (drop table & staging file & metadata).
    3. Seluruh raster layer (file & metadata).
    4. Seluruh layer group di GeoServer & database.
    5. WorkspaceMetadata di database.
    """
    meta = resolve_workspace(db, identifier)
    ws_name = meta.workspace_name if meta else identifier

    is_primary = getattr(key, "key_type", None) == ApiKeyType.PRIMARY
    if meta and not is_primary and meta.api_key_id != key.id:
        raise HTTPException(status_code=403, detail="You do not have permission to delete this workspace.")

    # 1. Hapus dari GeoServer (recurse=True menghapus semua datastore dan coverage store di GeoServer)
    try:
        geoserver_deleted = geoserver_client.delete_workspace(ws_name, recurse=recurse)
        logger.info(f"GeoServer delete workspace '{ws_name}' result: {geoserver_deleted}")
    except Exception as e:
        logger.warning(f"GeoServer delete_workspace exception for '{ws_name}': {e}")

    # 2. Hapus layer vector terkait dari PostGIS, disk, dan database
    try:
        vec_layers = db.query(VectorLayer).filter(VectorLayer.workspace_name == ws_name).all()
        for vec in vec_layers:
            try:
                with spatial_engine.begin() as conn:
                    conn.execute(text(f'DROP TABLE IF EXISTS "{vec.table_name}" CASCADE;'))
            except Exception as e:
                logger.warning(f"Drop table {vec.table_name} warning: {e}")
            if vec.file_path and os.path.exists(vec.file_path):
                try:
                    os.remove(vec.file_path)
                except Exception:
                    pass
            try:
                jobs = db.query(IngestJob).filter(IngestJob.result_layer_name == vec.table_name).all()
                for j in jobs:
                    if j.staging_file_path and os.path.exists(j.staging_file_path):
                        try:
                            os.remove(j.staging_file_path)
                        except Exception:
                            pass
                    db.delete(j)
            except Exception:
                pass
            db.delete(vec)

        # 3. Hapus layer raster terkait dari disk dan database
        ras_layers = db.query(RasterMetadata).filter(RasterMetadata.workspace_name == ws_name).all()
        for ras in ras_layers:
            if ras.file_path and os.path.exists(ras.file_path):
                try:
                    os.remove(ras.file_path)
                except Exception:
                    pass
            db.delete(ras)

        # 4. Hapus Layer Groups terkait
        groups = db.query(LayerGroupMetadata).filter(LayerGroupMetadata.workspace_name == ws_name).all()
        for g in groups:
            db.delete(g)

        # 5. Hapus baris metadata workspace
        db.query(WorkspaceMetadata).filter(WorkspaceMetadata.workspace_name == ws_name).delete()
        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Error cleaning up workspace '{ws_name}' records in database: {e}", exc_info=True)

    display_title = meta.display_name if meta else ws_name
    return {
        "success": True,
        "detail": f"Workspace '{display_title}' ({ws_name}) and all its layers have been deleted from GeoServer and database."
    }
