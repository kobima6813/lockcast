# lockcast with Rails (ActiveRecord)

lockcast reads SQL. Rails migrations are Ruby, so there is one extra step, and for day-to-day Rails development
[`strong_migrations`](https://github.com/ankane/strong_migrations) (free) is still the right in-editor guard. lockcast adds what
a rule cannot know: the size of your tables and what actually happens when the migration runs.

## Getting the SQL of a Rails migration

There is no built-in converter. Two ways that work:

1. **Run the migration on a scratch database with DDL logging**, then copy the statements:

   ```sh
   createdb app_scratch
   psql app_scratch -c "ALTER DATABASE app_scratch SET log_statement = 'ddl'"
   DATABASE_URL=postgresql:///app_scratch bin/rails db:migrate
   # statements are in the Postgres log; save them as migration.sql
   ```
2. **Diff `db/structure.sql`** before and after the migration (`config.active_record.schema_format = :sql`) and
   write the changing statements by hand for simple migrations.

Rails wraps each migration in a transaction on PostgreSQL unless you call `disable_ddl_transaction!`; lockcast's
default (`--tx file`) matches that. If the SQL file you give lockcast contains the text `disable_ddl_transaction!` (for example in a comment), or the line
`-- lockcast: no-transaction`, it treats the statements as running on their own.

## How the Part D benchmark did it

The 87 benchmark cases came from 12 Rails projects. The statements were extracted from the migrations by hand and
checked against a real run of each migration; they are listed in the Part D case manifest, which is not shipped in this repository.
Nothing in lockcast converts Ruby to SQL automatically, and we do not claim it does.
