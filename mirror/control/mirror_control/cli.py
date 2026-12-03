"""Local operator bootstrap; passwords are entered via a hidden prompt."""
import argparse
import getpass

from . import admins
from .db import Db


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db',required=True)
    parser.add_argument('--username',required=True)
    parser.add_argument('--reset-password',action='store_true')
    args=parser.parse_args()
    password=getpass.getpass('Password: ')
    if password!=getpass.getpass('Confirm password: '):
        parser.error('password confirmation differs')
    db=Db(args.db)
    def apply(c):
        if args.reset_password:
            who=admins.get_on(c,args.username)
            if who is None:raise ValueError('administrator not found')
            admins.set_password_on(c,who.admin_id,password)
        else:
            admins.create_on(c,args.username,password)
    db.write_now(apply)
    print('Administrator updated')


if __name__=='__main__':main()
