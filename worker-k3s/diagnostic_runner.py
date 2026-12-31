import sys, json, traceback, os, re
from pathlib import Path
import importlib.util
def load(name):
    """Load a chart file in place of the module that ships in the base image."""
    spec = importlib.util.spec_from_file_location("podcast_automation."+name,Path(__file__).with_name(name+".py"))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module

load("audioEditing")  # Before resumable, which imports audioManager.
load("travelrpg")
server_worker = load("resumable")
import report

class Diagnostics:
    def write(self, line):
        event=json.loads(line)
        if event.get("event")=="error":
            exc=sys.exc_info()[1]
            detail={"exception":type(exc).__name__}
            if exc:
                detail["frames"]=[(Path(f.filename).name,f.lineno,f.name) for f in traceback.extract_tb(exc.__traceback__)[-10:]]
                for key in ("errno","returncode","status_code"):
                    value=getattr(exc,key,None)
                    if isinstance(value,int): detail[key]=value
                if isinstance(exc,OSError) and exc.errno:
                    detail["reason"]=os.strerror(exc.errno)
                if isinstance(exc,ModuleNotFoundError): detail["module"]=exc.name
                if isinstance(exc,KeyError) and re.fullmatch("[a-z_]{1,32}",str(exc.args[0])): detail["field"]=exc.args[0]
                msg=(str(exc)+" "+str(getattr(exc,"stderr",""))).lower()
                detail["signals"]=[s for s in ("unrecognized option","option not found","invalid option","error opening input","error opening output","no space left","permission denied","not found","invalid data","out of memory","cannot allocate memory","timed out","rate limit","quota","broken pipe","invalid argument","no such file","encoder","decoder","unknown format","unsupported","missing","invalid literal","division by zero","não encontrado","não configurado") if s in msg]
            event["diagnostic"]=report.explain(exc,event,detail)
        return sys.__stdout__.write(json.dumps(event)+"\n")
    def flush(self): sys.__stdout__.flush()

if __name__=="__main__":
    from podcast_automation.audioManager import AudioManager
    report.install()
    original = AudioManager.ffmpeg
    def compatible(self, args, *a, **kw):
        threads = str(max(1, int(os.environ.get("OMP_NUM_THREADS","3"))))
        args = ["-filter_threads", threads, "-filter_complex_threads", threads, *args]
        return original(self, ["-filter_complex_script" if x=="-/filter_complex" else x for x in args], *a, **kw)
    AudioManager.ffmpeg = compatible
    # Only old sessions need the voice libraries.
    def legacy(payload, emit):
        import legacy
        return legacy.run(payload, server_worker, emit)
    sys.exit(server_worker.run_cli(stdout=Diagnostics(), extra=dict.fromkeys(("separate", "compose", "release"), legacy)))

