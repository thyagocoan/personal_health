// Drop startup identities before Next or any application dependency is loaded.
process.setgroups([]);
process.setgid(1000);
process.setuid(1000);
process.argv = [process.execPath, "/app/node_modules/next/dist/bin/next", "start", "--hostname", "0.0.0.0"];
await import("/app/node_modules/next/dist/bin/next");
