module.exports = {
  apps: [{
    name: "kyousan",
    script: "main.py",
    interpreter: "python3",
    cwd: "/home/rds9/bots/kyousan",
    autorestart: true,
    max_memory_restart: "300M"
  }]
};
