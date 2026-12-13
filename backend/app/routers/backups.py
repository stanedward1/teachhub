"""数据库备份 / 恢复路由。

🔴 全部端点要求 ``super_admin``
------------------------------
整个库是多租户的：一次「备份」导出的是**所有学校**的数据。把这份能力下放给
``school_admin`` 就是一次跨租户数据泄露（校级管理员能下载别的学校的全部档案、
成绩、AI 凭证明文密文）。因此本模块不提供「按校备份」，只给平台超管全库快照。

流程（前端对应「数据库备份」页）
--------------------------------
1. ``GET  /api/admin/backups``              列表 + 环境自检
2. ``POST /api/admin/backups``              立即备份
3. ``GET  /api/admin/backups/{name}/download``  下载到本机
4. ``POST /api/admin/backups/upload``       上传 .sql（换机器后回来）
5. ``POST /api/admin/backups/{name}/restore``   恢复（必须传 confirm="恢复"）
6. ``DELETE /api/admin/backups/{name}``     删除

恢复会**先自动备份当前库**再动手；恢复失败时返回的 ``detail`` 里给出那份自动备份的
文件名，用它再恢复一次即可回退。
"""
from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.deps import require_super_admin
from app.schemas import BackupDeleteOut, BackupNoteIn, RestoreIn
from app.services import backup_service

router = APIRouter(prefix="/api/admin/backups", tags=["数据库备份"])

super_dep = require_super_admin


@router.get("")
def list_backups(_=Depends(super_dep)):
    return backup_service.list_backups()


@router.post("")
def create_backup(
    payload: BackupNoteIn | None = None,
    user=Depends(super_dep),
    db: Session = Depends(get_db),
):
    """立即备份。body 可省略；给了 ``note`` 就截断到 200 字一并记录。"""
    note = (payload.note if payload else "") or ""
    return backup_service.create_backup(db, user, note=str(note)[:200])


@router.post("/upload")
def upload_backup(
    file: UploadFile = File(...),
    user=Depends(super_dep),
    db: Session = Depends(get_db),
):
    """上传一份 .sql 到备份目录。**只保存、不执行**，恢复要走 restore。

    🔴 走 service 的**流式**接收（R-4）：先 ``file.file.read()`` 再判大小，等于让
    任意大的 body 先占满内存、413 永远发不出去。
    🔴 事务边界在 service（``receive_uploaded_backup`` 内 ``audit`` + ``commit``）：
    路由层不再自行提交，与 ``create_backup`` / ``delete_backup`` 同口径。
    """
    return backup_service.receive_uploaded_backup(db, user, file.file, file.filename or "")


@router.get("/{name}/download")
def download_backup(name: str, _=Depends(super_dep)):
    full, filename = backup_service.read_backup(name)
    # media_type 用 octet-stream：让浏览器直接下载而不是尝试渲染 .sql
    return FileResponse(full, filename=filename, media_type="application/octet-stream")


@router.post("/{name}/restore")
def restore_backup(
    name: str, payload: RestoreIn, user=Depends(super_dep), db: Session = Depends(get_db)
):
    """恢复整个数据库。body 必须含 ``{"confirm": "恢复"}``（不可回滚操作）。

    返回体里的 ``schema_warning`` 非空时，前端必须显著提示 —— 说明备份的 schema
    版本与当前代码不一致，恢复后要立刻跑迁移（R-3）。
    """
    return backup_service.restore_backup(db, name, user, payload.confirm)


@router.delete("/{name}", response_model=BackupDeleteOut)
def delete_backup(name: str, user=Depends(super_dep), db: Session = Depends(get_db)):
    return backup_service.delete_backup(db, name, user)
