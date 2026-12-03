CREATE TABLE pb_task_files (
 task_id TEXT NOT NULL REFERENCES pb_tasks(task_id),
 file_id TEXT NOT NULL,
 PRIMARY KEY(task_id, file_id)
);
