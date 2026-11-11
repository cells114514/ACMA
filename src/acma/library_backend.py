"""Immutable virtual knowledge mounted beside SDK checkpoint scratch files."""
from pathlib import PurePosixPath
from types import MappingProxyType

from deepagents.backends.protocol import BackendProtocol,FileDownloadResponse,FileUploadResponse,LsResult,ReadResult,WriteResult,EditResult,DeleteResult


class SnapshotBackend(BackendProtocol):
    def __init__(self,files,on_read=None):self.files=MappingProxyType(dict(files));self.on_read=on_read

    def _path(self,path):
        if not isinstance(path,str) or '\\' in path or '..' in path.split('/') or not path.startswith('/'):return None
        return str(PurePosixPath(path))

    def ls(self,path):
        path=self._path(path)
        if path is None:return LsResult(error='invalid_path')
        prefix=path.rstrip('/')+'/';entries={}
        for name,body in self.files.items():
            if not name.startswith(prefix):continue
            rest=name[len(prefix):];first=rest.split('/')[0];target=prefix+first
            entries[target]={'path':target,'is_dir':'/' in rest,'size':len(body.encode()) if '/' not in rest else 0}
        return LsResult(entries=list(entries.values()))

    def download_files(self,paths):
        return [FileDownloadResponse(path=p,content=self.files[self._path(p)].encode() if self._path(p) in self.files else None,
            error=None if self._path(p) in self.files else 'file_not_found') for p in paths]

    def read(self,file_path,offset=0,limit=2000):
        path=self._path(file_path)
        if path not in self.files:return ReadResult(error='file_not_found')
        if offset<0 or limit<1:return ReadResult(error='invalid line range')
        lines=self.files[path].splitlines();selected=lines[offset:offset+limit]
        if self.on_read and selected:self.on_read(path,offset,len(selected),len(lines))
        if not selected:return ReadResult(file_data={'content':'','encoding':'utf-8'})
        end=offset+len(selected)
        return ReadResult(file_data={'content':'\n'.join(selected),'encoding':'utf-8'},total_lines=len(lines),start_line=offset+1,end_line=end,next_offset=end if end<len(lines) else None)

    def write(self,*args,**kwargs):return WriteResult(error='knowledge snapshot is read-only')
    def edit(self,*args,**kwargs):return EditResult(error='knowledge snapshot is read-only')
    def delete(self,*args,**kwargs):return DeleteResult(error='knowledge snapshot is read-only')
    def upload_files(self,files):return [FileUploadResponse(path=p,error='permission_denied') for p,_ in files]
