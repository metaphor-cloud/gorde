from gorde.core.snapshots import restic_tree_path


def test_restic_tree_path_normalises_windows_drives() -> None:
    assert restic_tree_path("/var/lib/gorde/staging/job") == "/var/lib/gorde/staging/job"
    assert restic_tree_path("/var/lib/gorde/staging/job/") == "/var/lib/gorde/staging/job"
    assert restic_tree_path("C:\\Users\\svc\\staging\\job") == "/C/Users/svc/staging/job"
    assert restic_tree_path("D:/gorde/staging/job/") == "/D/gorde/staging/job"
    assert restic_tree_path("/nightly__alpha.txt") == "/nightly__alpha.txt"
