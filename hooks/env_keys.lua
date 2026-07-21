--- No bin/ to expose; THREAD_DASHBOARD_HOME is the stable path the host
--- uses to build the container image (podman build $THREAD_DASHBOARD_HOME).
function PLUGIN:EnvKeys(ctx)
    return {
        { key = "THREAD_DASHBOARD_HOME", value = ctx.path },
    }
end
