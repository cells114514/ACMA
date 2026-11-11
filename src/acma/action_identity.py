"""Controller-side ownership admission, independent of model instructions."""
import json


def initialize(db):
    db.executescript('''CREATE TABLE IF NOT EXISTS run_owners(
      task_id TEXT PRIMARY KEY,run_id TEXT NOT NULL,revision INTEGER NOT NULL,active INTEGER NOT NULL);
      CREATE TABLE IF NOT EXISTS run_steps(task_id TEXT NOT NULL,step_id TEXT NOT NULL,
      revision INTEGER NOT NULL,state TEXT NOT NULL,PRIMARY KEY(task_id,step_id),FOREIGN KEY(task_id) REFERENCES run_owners(task_id));''')
    if 'identity' not in {r[1] for r in db.execute('PRAGMA table_info(actions)')}:db.execute('ALTER TABLE actions ADD COLUMN identity TEXT')


def bind(store,task,run,plan=None):
    with store.db() as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT INTO run_owners VALUES(?,?,?,1) ON CONFLICT(task_id) DO UPDATE SET run_id=excluded.run_id,revision=excluded.revision,active=1',
            (task,run,(plan or {}).get('revision',0)))
        if plan:
            if plan.get('task_id')!=task:raise ValueError('Controller plan belongs to another task')
            db.execute('DELETE FROM run_steps WHERE task_id=?',(task,))
            for step in plan.get('steps',[])+plan.get('historical_steps',[]):
                db.execute('INSERT INTO run_steps VALUES(?,?,?,?)',(task,step['id'],plan['revision'],step['status']))


def validate(db,task,identity,spec=None):
    owner=db.execute('SELECT * FROM run_owners WHERE task_id=?',(task,)).fetchone()
    if not owner:
        if identity:raise ValueError('Unregistered task/run identity')
        return # Legacy standalone controller clients retain their existing boundary.
    if not isinstance(identity,dict) or set(identity)!={'task_id','run_id','step_id','plan_revision','control_epoch','level'}:raise ValueError('Action ownership identity required')
    if identity['task_id']!=task or identity['run_id']!=owner['run_id'] or not owner['active']:raise ValueError('Action task/run mismatch or retired run')
    if identity['plan_revision']!=owner['revision']:raise ValueError('Action plan revision is stale')
    epoch=db.execute("SELECT coalesce(max(id),0) FROM events WHERE kind='control'").fetchone()[0]
    if identity['control_epoch']!=epoch:raise ValueError('Action control epoch is stale')
    if identity['level']=='step':
        step=db.execute('SELECT * FROM run_steps WHERE task_id=? AND step_id=?',(task,identity['step_id'])).fetchone()
        if not step or step['revision']!=owner['revision'] or step['state'] in {'replaced','cancelled'}:raise ValueError('Action step is not part of this task plan')
    elif identity['level']!='task' or identity['step_id'] is not None:raise ValueError('Invalid task-level action identity')
    elif spec is not None and (spec.get('kind')!='observe' or spec.get('tool')!='get_desktop_state'):
        raise ValueError('Task-level identity is only for explicit desktop verification capture; actions require an owning step')


def retire(store,task,run):
    with store.db() as db:db.execute('UPDATE run_owners SET active=0 WHERE task_id=? AND run_id=?',(task,run))
