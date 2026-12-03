"""Repair only Nginx-owned private origin log; never follow links or relax modes."""
import os
import stat


def repair(path='/var/log/chatshare-edge/edge-origin.log'):
    parent=os.path.dirname(path)
    s=os.lstat(parent)
    if not stat.S_ISDIR(s.st_mode) or s.st_uid!=0 or stat.S_IMODE(s.st_mode)!=0o700:
        raise RuntimeError('unsafe_log_directory')
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd)
        if not stat.S_ISREG(s.st_mode) or s.st_nlink!=1 or stat.S_IMODE(s.st_mode)!=0o600 or s.st_uid not in (0,33) or s.st_gid!=0:
            raise RuntimeError('unsafe_log_metadata')
        if s.st_uid==33:os.fchown(fd,0,0)
    finally:os.close(fd)

if __name__=='__main__':repair()
