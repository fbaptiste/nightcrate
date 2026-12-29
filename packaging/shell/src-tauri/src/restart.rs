use crate::update::{api_request, release};
use crate::BackendSlot;
use std::sync::atomic::{AtomicBool, Ordering};
use tauri::{AppHandle, Manager};

static LIFECYCLE_ACTIVE: AtomicBool = AtomicBool::new(false);

#[derive(Debug)]
pub(crate) struct LifecycleGuard;

impl LifecycleGuard {
    pub(crate) fn acquire() -> Result<Self, ()> {
        LIFECYCLE_ACTIVE
            .compare_exchange(false, true, Ordering::AcqRel, Ordering::Acquire)
            .map(|_| Self)
            .map_err(|_| ())
    }
}

impl Drop for LifecycleGuard {
    fn drop(&mut self) {
        LIFECYCLE_ACTIVE.store(false, Ordering::Release);
    }
}

#[tauri::command]
pub async fn restart_app(app: AppHandle, token: String) -> Result<(), String> {
    let _guard = LifecycleGuard::acquire()
        .map_err(|_| "NightCrate is already installing or restarting.".to_owned())?;
    let port = app
        .state::<BackendSlot>()
        .0
        .lock()
        .unwrap()
        .as_ref()
        .and_then(|backend| backend.port())
        .ok_or_else(|| "The NightCrate backend is unavailable.".to_owned())?;

    if api_request(port, "POST", "/api/app/install-barrier", &token).is_err() {
        release(port, &token);
        return Err("NightCrate is still doing work.".to_owned());
    }

    if let Some(backend) = app.state::<BackendSlot>().0.lock().unwrap().take() {
        backend.stop();
    }
    app.restart();
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lifecycle_guard_refuses_a_second_holder_and_releases_on_drop() {
        let first = LifecycleGuard::acquire().unwrap();
        assert!(LifecycleGuard::acquire().is_err());
        drop(first);
        assert!(LifecycleGuard::acquire().is_ok());
    }
}
