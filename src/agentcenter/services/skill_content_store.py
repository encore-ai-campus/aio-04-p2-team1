"""One canonical byte container per organization/package hash; origins remain separate."""

import hashlib
import io
import zipfile

from .skill_package import canonical_skill_files, package_snapshot


def ensure_content(store, artifact_store, organization_id, files, package):
    from .catalog.importer import _store_artifact

    if package_snapshot(files) != package:
        raise ValueError("canonical package inventory mismatch")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for file in sorted(canonical_skill_files(files), key=lambda f: f.path.encode("utf-8")):
            info = zipfile.ZipInfo(file.path, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, file.content)
    data = buffer.getvalue()
    existing = store.get_skill_content(organization_id, package["package_sha256"])
    if existing:
        ref = store.get_artifact_ref(existing["artifact_ref_id"])
        if (
            not ref
            or ref.get("deleted_at")
            or ref.get("organization_id") != organization_id
            or ref.get("sha256") != hashlib.sha256(data).hexdigest()
            or artifact_store.read(organization_id, ref["storage_key"]) != data
        ):
            raise ValueError("stored canonical content integrity error")
        return ref
    return _store_artifact(
        store, artifact_store, organization_id, data, media_type="application/zip"
    )
