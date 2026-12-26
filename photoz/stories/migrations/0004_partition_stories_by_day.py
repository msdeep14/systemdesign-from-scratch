from datetime import UTC, datetime, timedelta

from django.db import migrations


def _partition_forward(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT relkind FROM pg_class
            WHERE relname = 'stories_story' AND relnamespace = 'public'::regnamespace
            """
        )
        row = cursor.fetchone()
        if row and row[0] == "p":
            return

        cursor.execute("ALTER TABLE stories_story RENAME TO stories_story_legacy;")
        cursor.execute("DROP INDEX IF EXISTS stories_sto_user_id_ec4298_idx;")
        cursor.execute(
            """
            CREATE TABLE stories_story (
                id bigint NOT NULL,
                image varchar(100) NOT NULL,
                caption text NOT NULL,
                created_at timestamptz NOT NULL,
                expires_at timestamptz NOT NULL,
                user_id integer NOT NULL,
                PRIMARY KEY (id, created_at)
            ) PARTITION BY RANGE (created_at);
            """
        )
        cursor.execute(
            "CREATE INDEX stories_sto_user_id_ec4298_idx ON stories_story (user_id, created_at);"
        )
        cursor.execute("CREATE TABLE stories_story_default PARTITION OF stories_story DEFAULT;")

        today = datetime.now(UTC).date()
        for offset in range(-1, 4):
            day = today + timedelta(days=offset)
            next_day = day + timedelta(days=1)
            part_name = f"stories_story_{day.strftime('%Y_%m_%d')}"
            cursor.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {part_name}
                PARTITION OF stories_story
                FOR VALUES FROM ('{day.isoformat()} 00:00:00+00')
                TO ('{next_day.isoformat()} 00:00:00+00');
                """
            )

        cursor.execute(
            """
            INSERT INTO stories_story (id, image, caption, created_at, expires_at, user_id)
            SELECT id, image, caption, created_at, expires_at, user_id
            FROM stories_story_legacy;
            """
        )
        cursor.execute("DROP TABLE stories_story_legacy;")


def _partition_reverse(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return

    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT relkind FROM pg_class
            WHERE relname = 'stories_story' AND relnamespace = 'public'::regnamespace
            """
        )
        row = cursor.fetchone()
        if not row or row[0] != "p":
            return

        cursor.execute("ALTER TABLE stories_story RENAME TO stories_story_part;")
        cursor.execute(
            """
            CREATE TABLE stories_story (
                id bigint NOT NULL PRIMARY KEY,
                image varchar(100) NOT NULL,
                caption text NOT NULL,
                created_at timestamptz NOT NULL,
                expires_at timestamptz NOT NULL,
                user_id integer NOT NULL
            );
            """
        )
        cursor.execute(
            "CREATE INDEX stories_sto_user_id_ec4298_idx ON stories_story (user_id, created_at);"
        )
        cursor.execute(
            """
            INSERT INTO stories_story (id, image, caption, created_at, expires_at, user_id)
            SELECT id, image, caption, created_at, expires_at, user_id
            FROM stories_story_part;
            """
        )
        cursor.execute("DROP TABLE stories_story_part CASCADE;")


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0004_alter_notification_membership_and_more"),
        ("stories", "0003_alter_story_id_alter_story_user"),
    ]

    operations = [
        migrations.RunPython(_partition_forward, _partition_reverse),
    ]
