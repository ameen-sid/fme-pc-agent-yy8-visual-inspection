module.exports = {
    apps: [
        {
            name: "yy8-visual-agent",
            script: "yy8_visual_agent.py",
            cwd: __dirname,
            interpreter: "python",
            interpreter_args: "-u",
            args: "--config config.json",
            windowsHide: true,
            autorestart: true,
            watch: false,
            min_uptime: "10s",
            max_restarts: 10,
            restart_delay: 5000,
            env: {
                PYTHONUNBUFFERED: "1",
            },
        },
    ],
};
