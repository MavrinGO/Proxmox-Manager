import json, os, subprocess, tempfile, queue, threading, signal
import time
from pathlib import Path
from celery import Celery
from redis import Redis
from .core import SessionLocal, decrypt, encrypt
from .models import Job, VMReservation, VMSSHCredential

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
ROOT = Path(os.getenv("ANSIBLE_ROOT", "/workspace/ansible"))
celery = Celery("proxmox_manager", broker=REDIS_URL, backend=REDIS_URL)
redis = Redis.from_url(REDIS_URL, decode_responses=True)

def emit(job_id, message, progress=None):
    line = message.rstrip("\r\n")
    line = line.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n").replace("\\t", "\t")
    redis.publish(f"job:{job_id}", json.dumps({"line": line, "progress": progress}))
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if job:
            job.log = (job.log + line + "\n")[-200000:]
            if progress is not None: job.progress = progress
            db.commit()

@celery.task(bind=True)
def run_playbook(self, job_id, playbook, encrypted_vars=None):
    if redis.exists(f"job:{job_id}:cancel"):
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            if job: job.status = "cancelled"; db.commit()
            reservation = db.get(VMReservation, job_id)
            if reservation: db.delete(reservation); db.commit()
        emit(job_id, "Задача отменена до запуска")
        redis.delete(f"job:{job_id}:cancel")
        return
    try:
        extra_vars = json.loads(decrypt(encrypted_vars)) if encrypted_vars else {}
    except Exception as exc:
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            if job:
                job.status = "failed"
                job.log = (job.log + f"Не удалось расшифровать параметры задачи: {exc}\n")[-200000:]
                reservation = db.get(VMReservation, job_id)
                if reservation: db.delete(reservation)
                db.commit()
        return
    with SessionLocal() as db:
        job = db.get(Job, job_id)
        if not job: return
        job.progress = 1
        db.commit()
    emit(job_id, f"Ожидание слота Ansible: {playbook}", 1)
    vars_file = None
    inventory_file = None
    key_file = None
    host_key_files = []
    slot = None
    try:
        limit = int(redis.get("max_parallel_jobs") or os.getenv("MAX_PARALLEL_JOBS", "2"))
        while slot is None:
            if redis.exists(f"job:{job_id}:cancel"):
                with SessionLocal() as db:
                    job = db.get(Job, job_id)
                    if job: job.status = "cancelled"; db.commit()
                    reservation = db.get(VMReservation, job_id)
                    if reservation: db.delete(reservation); db.commit()
                emit(job_id, "Задача отменена в очереди")
                redis.delete(f"job:{job_id}:cancel")
                return
            for n in range(max(1, limit)):
                candidate = f"proxmox:ansible:slot:{n}"
                if redis.set(candidate, job_id, nx=True, ex=86400):
                    slot = candidate
                    break
            if slot is None: time.sleep(2)
        if redis.exists(f"job:{job_id}:cancel"):
            with SessionLocal() as db:
                job = db.get(Job, job_id)
                if job: job.status = "cancelled"; db.commit()
                reservation = db.get(VMReservation, job_id)
                if reservation: db.delete(reservation); db.commit()
            emit(job_id, "Задача отменена перед запуском")
            return
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            if job: job.status, job.progress = "running", 2; db.commit()
        emit(job_id, f"Запуск Ansible: {playbook}", 2)
        command = ["ansible-playbook", str(playbook)]
        inventory = extra_vars.pop("__inventory", None)
        inventory_file = None
        key_file = None
        ssh_key = extra_vars.pop("__ssh_key", None)
        host_keys = extra_vars.pop("__host_keys", {})
        if ssh_key:
            fd, key_file = tempfile.mkstemp(prefix="proxmox-ssh-", suffix=".key")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(ssh_key)
            command += ["--private-key", key_file]
        if inventory:
            if isinstance(inventory, dict) and host_keys:
                host_vars = inventory.get("all", {}).get("children", {}).get("guests", {}).get("hosts", {})
                for host, private_key in host_keys.items():
                    fd, host_key_path = tempfile.mkstemp(prefix="proxmox-guest-ssh-", suffix=".key")
                    os.fchmod(fd, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as f: f.write(private_key)
                    host_key_files.append(host_key_path)
                    if host in host_vars: host_vars[host]["ansible_ssh_private_key_file"] = host_key_path
            inventory_json = isinstance(inventory, dict)
            fd, inventory_file = tempfile.mkstemp(prefix="proxmox-inventory-", suffix=".json" if inventory_json else ".ini")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(inventory, f) if inventory_json else f.write(inventory)
            command += ["--inventory", inventory_file]
        if extra_vars:
            fd, vars_file = tempfile.mkstemp(prefix="proxmox-vars-", suffix=".json")
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f: json.dump(extra_vars, f)
            command += ["--extra-vars", f"@{vars_file}"]
        started_at = time.monotonic()
        proc = subprocess.Popen(command, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1, start_new_session=True)
        progress = 2
        lines = queue.Queue()
        def read_output():
            for output_line in proc.stdout:
                lines.put(output_line)
            lines.put(None)
        reader = threading.Thread(target=read_output, daemon=True)
        reader.start()
        cancelled = False
        finished_output = False
        while proc.poll() is None or not finished_output:
            if redis.exists(f"job:{job_id}:cancel") and proc.poll() is None:
                cancelled = True
                try: os.killpg(proc.pid, signal.SIGTERM)
                except ProcessLookupError: pass
                try: proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try: os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError: pass
                    proc.wait()
                emit(job_id, "Ansible process cancelled")
            try: line = lines.get(timeout=0.25)
            except queue.Empty: continue
            if line is None:
                finished_output = True
                continue
            if line.startswith(("PLAY [", "TASK [", "RUNNING HANDLER [")):
                progress = min(95, progress + 3)
            emit(job_id, line, progress if line.startswith(("PLAY [", "TASK [", "RUNNING HANDLER [")) else None)
        code = proc.wait()
        elapsed = max(0, int(time.monotonic() - started_at))
        if code == 0 and not cancelled and extra_vars.get("vms") and extra_vars.get("cipassword"):
            with SessionLocal() as db:
                for vm in extra_vars["vms"].values():
                    vmid = int(vm["vmid"])
                    db.query(VMSSHCredential).filter(
                        VMSSHCredential.ip == vm["ipaddress"],
                        VMSSHCredential.vmid != vmid,
                    ).delete(synchronize_session=False)
                    credential = db.get(VMSSHCredential, vmid) or VMSSHCredential(vmid=vmid, ip=vm["ipaddress"], username=extra_vars.get("ciuser", "mavrin"), encrypted_password="")
                    credential.ip = vm["ipaddress"]
                    credential.username = extra_vars.get("ciuser", "mavrin")
                    credential.encrypted_password = encrypt(extra_vars["cipassword"])
                    db.add(credential)
                db.commit()
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            job.status = "cancelled" if cancelled else ("success" if code == 0 else "failed")
            job.progress = 100 if code == 0 and not cancelled else job.progress
            db.commit()
        emit(job_id, "Задача отменена" if cancelled else ("Задача завершена успешно" if code == 0 else f"Ansible завершился с кодом {code}"), 100 if code == 0 and not cancelled else None)
        emit(job_id, f"Время выполнения: {elapsed // 60} мин {elapsed % 60} сек")
    except Exception as exc:
        emit(job_id, f"Ошибка запуска: {exc}")
        with SessionLocal() as db:
            job = db.get(Job, job_id)
            if job: job.status = "failed"; db.commit()
    finally:
        if vars_file:
            Path(vars_file).unlink(missing_ok=True)
        if 'inventory_file' in locals() and inventory_file:
            Path(inventory_file).unlink(missing_ok=True)
        if key_file:
            Path(key_file).unlink(missing_ok=True)
        for host_key_file in host_key_files:
            Path(host_key_file).unlink(missing_ok=True)
        if slot: redis.delete(slot)
        redis.delete(f"job:{job_id}:cancel")
        with SessionLocal() as db:
            reservation = db.get(VMReservation, job_id)
            if reservation: db.delete(reservation); db.commit()
