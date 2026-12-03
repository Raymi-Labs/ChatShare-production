import uvicorn

from .web import create_app

if __name__=='__main__':uvicorn.run(create_app(),host='0.0.0.0',port=8920,access_log=False)
